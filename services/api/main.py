"""
Kestrel Engineering Docs Assistant: query API.

POST /ask   {"question": "..."}  ->  {"answer": "...", "sources": [...], ...}
GET  /health

Who is asking (their groups):
  AUTH_MODE=dev   groups come from the X-Test-Groups header, e.g. "ENG-Design,QA".
                  For local testing ONLY: anyone can claim any group.
  AUTH_MODE=entra (next step) groups come from a verified Entra ID token. Never from
                  the request body or a header the client controls.

Run locally (from the repo root):
    uvicorn main:app --app-dir services/api --reload
"""

import os
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from answer import Answerer
from db import DatabaseWaking, db_from_env
from materials import MaterialLookup
from retrieval import Retriever

REGION = os.environ.get("AWS_REGION", "us-east-2")
AUTH_MODE = os.environ.get("AUTH_MODE", "dev")
MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-haiku-4-5-20251001-v1:0")

app = FastAPI(title="Kestrel Engineering Docs Assistant")
_retriever: Retriever | None = None
_answerer: Answerer | None = None
_materials: MaterialLookup | None = None


def services():
    """Create AWS clients on first use, so /health works even without AWS settings."""
    global _retriever, _answerer, _materials
    if _retriever is None:
        try:
            db = db_from_env()
        except KeyError as missing:
            raise HTTPException(500, f"Server is missing setting {missing}")
        _retriever = Retriever(db, REGION)
        _materials = MaterialLookup(db)
        _answerer = Answerer(MODEL_ID, REGION)
    return _retriever, _answerer, _materials


def current_groups(x_test_groups: str | None = Header(default=None)) -> list[str]:
    """
    The one place the user's groups come from. An empty list is allowed on purpose:
    RLS then shows nothing (default deny), so a missing login can never widen access.
    """
    if AUTH_MODE == "dev":
        return [g.strip() for g in (x_test_groups or "").split(",") if g.strip()]
    raise HTTPException(501, "Entra ID authentication is not configured yet")


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=1000)


DEMO_PAGE = Path(__file__).with_name("demo.html")


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def demo_page():
    """The demo UI: pick a user, ask a question, see the answer and its sources."""
    return DEMO_PAGE.read_text()


@app.get("/health")
def health():
    return {"status": "ok", "auth_mode": AUTH_MODE, "model": MODEL_ID,
            "db_mode": os.environ.get("DB_MODE", "dataapi")}


@app.post("/ask")
def ask(req: AskRequest, groups: list[str] = Depends(current_groups)):
    retriever, answerer, materials = services()
    vector = retriever.embed(req.question)
    try:
        hits = retriever.search(vector, groups)
        # The tool closes over THIS request's groups: the model chooses what to look
        # up, never whose permissions the lookup runs with.
        text, truncated, rows = answerer.answer(
            req.question, hits, lookup=lambda tool_input: materials.run(tool_input, groups))
    except DatabaseWaking:
        # 503 + Retry-After tells the client "temporary, try again soon",
        # instead of a 500 that looks like a bug.
        raise HTTPException(503, "The database is waking up; retry in a few seconds",
                            headers={"Retry-After": "10"})
    table_sources = {(r["doc_number"], r["revision"]) for r in rows}
    return {
        "answer": text,
        "sources": [h.as_dict() for h in hits]
                   + [{"doc_number": d, "revision": r, "kind": "table"} for d, r in sorted(table_sources)],
        "table_rows": rows,
        "groups_used": groups,
        "model": MODEL_ID,
        "truncated": truncated,
    }
