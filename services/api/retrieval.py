"""
Retrieval: embed the question, then search Aurora AS THE USER.

Every search runs inside one transaction that first switches to the app_reader
role and sets the user's groups, the exact pattern scripts/test_rls.py proved.
RLS then removes every chunk the user may not see BEFORE pgvector ranks them.

Locally this goes through the RDS Data API (the laptop cannot reach Aurora's
private subnet). In ECS we will swap in a direct IAM-auth connection; the SQL
does not change.
"""

import json
import time
from dataclasses import asdict, dataclass

import boto3

EMBED_MODEL = "amazon.titan-embed-text-v2:0"


class DatabaseWaking(Exception):
    """Aurora is still resuming after the retries ran out; the caller should retry shortly."""


@dataclass
class Hit:
    doc_number: str
    revision: str
    title: str
    release_status: str
    page: int | None
    content: str
    distance: float

    def as_dict(self):
        d = asdict(self)
        d.pop("content")                       # the API returns sources without the full text
        d["distance"] = round(d["distance"], 4)
        return d


def _p(name, value):
    if value is None:
        return {"name": name, "value": {"isNull": True}}
    if isinstance(value, int):
        return {"name": name, "value": {"longValue": value}}
    return {"name": name, "value": {"stringValue": str(value)}}


SEARCH_SQL = """
SELECT d.doc_number, d.revision, d.title, d.release_status, c.page, c.content,
       c.embedding <=> CAST(:q AS vector) AS distance
FROM chunks c
JOIN documents d ON d.id = c.document_id
{extra_where}
ORDER BY distance
LIMIT :k
"""


class Retriever:
    def __init__(self, cluster_arn: str, secret_arn: str, database: str, region: str):
        self.rds = boto3.client("rds-data", region_name=region)
        self.bedrock = boto3.client("bedrock-runtime", region_name=region)
        self.base = {"resourceArn": cluster_arn, "secretArn": secret_arn, "database": database}

    # -- embedding -----------------------------------------------------------
    def embed(self, text: str) -> list[float]:
        body = json.dumps({"inputText": text, "dimensions": 1024, "normalize": True})
        resp = self.bedrock.invoke_model(modelId=EMBED_MODEL, body=body)
        return json.loads(resp["body"].read())["embedding"]

    # -- database helpers ----------------------------------------------------
    def _exec(self, sql, params, tx):
        return self.rds.execute_statement(**self.base, sql=sql, transactionId=tx,
                                          parameters=[_p(k, v) for k, v in params.items()])

    @staticmethod
    def _rows_to_hits(resp) -> list[Hit]:
        hits = []
        for r in resp.get("records", []):
            page = r[4].get("longValue")                       # NULL page comes back as isNull
            hits.append(Hit(r[0]["stringValue"], r[1]["stringValue"], r[2].get("stringValue", ""),
                            r[3]["stringValue"], page, r[5]["stringValue"], float(r[6]["doubleValue"])))
        return hits

    def _begin_with_wake(self, attempts: int = 10, wait_seconds: float = 3.0) -> str:
        """
        Start a transaction, waiting if Aurora is waking from auto-pause (about 15 s).
        Only the FIRST call after a pause needs this; later calls succeed at once.
        """
        for attempt in range(attempts):
            try:
                return self.rds.begin_transaction(**self.base)["transactionId"]
            except self.rds.exceptions.DatabaseResumingException:
                print(f"Aurora is resuming from auto-pause, retry {attempt + 1}/{attempts}", flush=True)
                time.sleep(wait_seconds)
        raise DatabaseWaking()

    # -- the search ----------------------------------------------------------
    def search(self, question_vector: list[float], groups: list[str], k: int = 8) -> list[Hit]:
        """
        Returns the k closest chunks the user may see. If a hit comes from a
        Superseded revision and no Released revision of that document made the
        list, the Released one is pulled in too, so the answer can say which to follow.
        """
        q = "[" + ",".join(f"{v:.7f}" for v in question_vector) + "]"
        tx = self._begin_with_wake()
        try:
            # Become the user. SET LOCAL and set_config(..., true) both end with the transaction.
            self._exec("SET LOCAL ROLE app_reader", {}, tx)
            self._exec("SELECT set_config('app.user_groups', :g, true)", {"g": ",".join(groups)}, tx)

            hits = self._rows_to_hits(self._exec(SEARCH_SQL.format(extra_where=""), {"q": q, "k": k}, tx))

            released = {h.doc_number for h in hits if h.release_status == "Released"}
            stale = {h.doc_number for h in hits if h.release_status == "Superseded"} - released
            for doc_number in sorted(stale):
                extra = self._exec(
                    SEARCH_SQL.format(extra_where="WHERE d.doc_number = :doc AND d.release_status = 'Released'"),
                    {"q": q, "k": 2, "doc": doc_number}, tx)
                hits.extend(self._rows_to_hits(extra))       # still filtered by RLS
            return hits
        finally:
            # Read-only work: roll back, which also drops the role and the groups.
            self.rds.rollback_transaction(resourceArn=self.base["resourceArn"],
                                          secretArn=self.base["secretArn"], transactionId=tx)
