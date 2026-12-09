"""
Retrieval: embed the question, then search Aurora AS THE USER.

Every search runs inside one read-only transaction that first switches to the
app_reader group role and sets the user's groups, the exact pattern
scripts/test_rls.py proved. RLS then removes every chunk the user may not see
BEFORE pgvector ranks them.

Which connection that transaction uses (Data API locally, IAM-auth as api_svc
in ECS) is decided in db.py; this file does not care.
"""

import json
from dataclasses import asdict, dataclass

import boto3

EMBED_MODEL = "amazon.titan-embed-text-v2:0"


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


SEARCH_SQL = """
SELECT d.doc_number, d.revision, coalesce(d.title, ''), d.release_status, c.page, c.content,
       c.embedding <=> CAST(:q AS vector) AS distance
FROM chunks c
JOIN documents d ON d.id = c.document_id
{extra_where}
ORDER BY distance
LIMIT :k
"""


def _hits(result) -> list[Hit]:
    return [Hit(r[0], r[1], r[2], r[3], r[4], r[5], float(r[6])) for r in result.rows]


class Retriever:
    def __init__(self, db, region: str):
        self.db = db
        self.bedrock = boto3.client("bedrock-runtime", region_name=region)

    def embed(self, text: str) -> list[float]:
        body = json.dumps({"inputText": text, "dimensions": 1024, "normalize": True})
        resp = self.bedrock.invoke_model(modelId=EMBED_MODEL, body=body)
        return json.loads(resp["body"].read())["embedding"]

    def search(self, question_vector: list[float], groups: list[str], k: int = 8) -> list[Hit]:
        """
        Returns the k closest chunks the user may see. If a hit comes from a
        Superseded revision and no Released revision of that document made the
        list, the Released one is pulled in too, so the answer can say which to follow.
        """
        q = "[" + ",".join(f"{v:.7f}" for v in question_vector) + "]"
        with self.db.transaction(readonly=True) as tx:
            # Become the user. SET LOCAL and set_config(..., true) both end with the transaction.
            tx.execute("SET LOCAL ROLE app_reader")
            tx.execute("SELECT set_config('app.user_groups', :g, true)", {"g": ",".join(groups)})

            hits = _hits(tx.execute(SEARCH_SQL.format(extra_where=""), {"q": q, "k": k}))

            released = {h.doc_number for h in hits if h.release_status == "Released"}
            stale = {h.doc_number for h in hits if h.release_status == "Superseded"} - released
            for doc_number in sorted(stale):
                hits.extend(_hits(tx.execute(
                    SEARCH_SQL.format(extra_where="WHERE d.doc_number = :doc AND d.release_status = 'Released'"),
                    {"q": q, "k": 2, "doc": doc_number})))           # still filtered by RLS
            return hits
