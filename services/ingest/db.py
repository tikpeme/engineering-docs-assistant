"""
Database access with two interchangeable backends, chosen by DB_MODE:

  DB_MODE=dataapi  (default; local development)
      SQL over the RDS Data API, logging in with the Secrets Manager secret.
      Works from a laptop, which cannot reach Aurora's private subnet.
      Needs: DB_CLUSTER_ARN, DB_SECRET_ARN

  DB_MODE=iam      (ECS)
      A direct Postgres connection as a dedicated login role (api_svc or
      ingest_svc), authenticated with a 15-minute IAM token generated from the
      task role. No passwords anywhere. TLS with certificate verification.
      Needs: DB_HOST, DB_USER  (and the RDS CA bundle at DB_CA_PATH)

Both expose the same interface, so the rest of the code does not care:

    with db.transaction() as tx:            # commit on success, rollback on error
        result = tx.execute("SELECT ... WHERE id = :id", {"id": 7})
        result.rows       # list of tuples
        result.rowcount   # rows changed by INSERT/UPDATE/DELETE

    with db.transaction(readonly=True) as tx:   # always rolled back at the end
        ...

SQL uses :name parameters in both modes (converted for psycopg automatically).
Avoid a literal % in SQL: psycopg treats it as a parameter marker.
"""

import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

import boto3


class DatabaseWaking(Exception):
    """Aurora was still resuming from auto-pause after all retries."""


@dataclass
class Result:
    rows: list = field(default_factory=list)
    rowcount: int = 0


WAKE_ATTEMPTS = 10
WAKE_WAIT_SECONDS = 3.0


# ---------------------------------------------------------------------------
# Data API backend (local development)
# ---------------------------------------------------------------------------
def _dataapi_param(name, value):
    if value is None:
        return {"name": name, "value": {"isNull": True}}
    if isinstance(value, bool):                       # before int: bool is an int in Python
        return {"name": name, "value": {"booleanValue": value}}
    if isinstance(value, int):
        return {"name": name, "value": {"longValue": value}}
    if isinstance(value, float):
        return {"name": name, "value": {"doubleValue": value}}
    return {"name": name, "value": {"stringValue": str(value)}}


def _dataapi_field(f: dict):
    if f.get("isNull"):
        return None
    for key in ("stringValue", "longValue", "doubleValue", "booleanValue"):
        if key in f:
            return f[key]
    return None


class _DataApiTx:
    def __init__(self, db, tx_id):
        self.db, self.tx_id = db, tx_id

    def execute(self, sql: str, params: dict | None = None) -> Result:
        resp = self.db.client.execute_statement(
            **self.db.base, sql=sql, transactionId=self.tx_id,
            parameters=[_dataapi_param(k, v) for k, v in (params or {}).items()])
        rows = [tuple(_dataapi_field(f) for f in rec) for rec in resp.get("records", [])]
        return Result(rows, resp.get("numberOfRecordsUpdated", 0))


class DataApiDB:
    mode = "dataapi"

    def __init__(self, cluster_arn: str, secret_arn: str, database: str, region: str):
        self.client = boto3.client("rds-data", region_name=region)
        self.base = {"resourceArn": cluster_arn, "secretArn": secret_arn, "database": database}

    def _begin(self) -> str:
        for attempt in range(WAKE_ATTEMPTS):
            try:
                return self.client.begin_transaction(**self.base)["transactionId"]
            except self.client.exceptions.DatabaseResumingException:
                print(f"Aurora is resuming from auto-pause, retry {attempt + 1}/{WAKE_ATTEMPTS}", flush=True)
                time.sleep(WAKE_WAIT_SECONDS)
        raise DatabaseWaking()

    @contextmanager
    def transaction(self, readonly: bool = False):
        tx_id = self._begin()
        arn, secret = self.base["resourceArn"], self.base["secretArn"]
        try:
            yield _DataApiTx(self, tx_id)
        except Exception:
            self.client.rollback_transaction(resourceArn=arn, secretArn=secret, transactionId=tx_id)
            raise
        if readonly:
            self.client.rollback_transaction(resourceArn=arn, secretArn=secret, transactionId=tx_id)
        else:
            self.client.commit_transaction(resourceArn=arn, secretArn=secret, transactionId=tx_id)


# ---------------------------------------------------------------------------
# IAM-auth backend (ECS)
# ---------------------------------------------------------------------------
# ":name" -> "%(name)s", but leave Postgres "::type" casts alone
_PARAM_RE = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")


def to_psycopg(sql: str) -> str:
    return _PARAM_RE.sub(r"%(\1)s", sql)


class _IamTx:
    def __init__(self, cur):
        self.cur = cur

    def execute(self, sql: str, params: dict | None = None) -> Result:
        self.cur.execute(to_psycopg(sql), params or {})
        rows = self.cur.fetchall() if self.cur.description else []
        return Result(rows, max(self.cur.rowcount, 0))


class IamDB:
    mode = "iam"

    def __init__(self, host: str, user: str, database: str, region: str,
                 port: int = 5432, ca_path: str = "/app/rds-ca.pem"):
        self.rds = boto3.client("rds", region_name=region)
        self.host, self.user, self.database = host, user, database
        self.region, self.port, self.ca_path = region, port, ca_path

    def _connect(self):
        import psycopg                                # only needed in this mode
        for attempt in range(WAKE_ATTEMPTS):
            # The token is a signed request computed locally from the task role's
            # credentials (no network call), valid for 15 minutes. A fresh one per
            # connection means expiry never matters.
            token = self.rds.generate_db_auth_token(
                DBHostname=self.host, Port=self.port, DBUsername=self.user, Region=self.region)
            try:
                return psycopg.connect(
                    host=self.host, port=self.port, dbname=self.database, user=self.user,
                    password=token, connect_timeout=10,
                    sslmode="verify-full", sslrootcert=self.ca_path)  # IAM auth requires TLS
            except psycopg.OperationalError as e:
                # A paused Aurora refuses or times out the first connections while resuming
                print(f"Database connection failed ({e.__class__.__name__}), "
                      f"retry {attempt + 1}/{WAKE_ATTEMPTS}", flush=True)
                time.sleep(WAKE_WAIT_SECONDS)
        raise DatabaseWaking()

    @contextmanager
    def transaction(self, readonly: bool = False):
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                yield _IamTx(cur)
            conn.rollback() if readonly else conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


# ---------------------------------------------------------------------------
def db_from_env():
    """Build the backend named by DB_MODE from environment variables."""
    region = os.environ.get("AWS_REGION", "us-east-2")
    database = os.environ.get("DB_NAME", "docs")
    mode = os.environ.get("DB_MODE", "dataapi")
    if mode == "iam":
        return IamDB(os.environ["DB_HOST"], os.environ["DB_USER"], database, region,
                     ca_path=os.environ.get("DB_CA_PATH", "/app/rds-ca.pem"))
    if mode == "dataapi":
        return DataApiDB(os.environ["DB_CLUSTER_ARN"], os.environ["DB_SECRET_ARN"], database, region)
    raise ValueError(f"Unknown DB_MODE {mode!r}; use 'iam' or 'dataapi'")
