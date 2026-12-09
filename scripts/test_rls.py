"""
Prove Row-Level Security: inside a read-only transaction, switch to the
app_reader group role, pretend to be users with different groups, and show
exactly which documents and chunks each one can see.

Runs through the same database module as the services (services/api/db.py),
so locally it uses the Data API as dbadmin, which is allowed to SET ROLE
app_reader because the schema grants it that membership.

Usage (from the repo root, after `source scripts/env.sh`):
    python scripts/test_rls.py
"""

import sys

sys.path.insert(0, "services/api")
from db import db_from_env  # noqa: E402

CASES = [
    ("Design engineer", ["ENG-Design"]),
    ("Quality inspector", ["QA"]),
    ("Buyer", ["Procurement"]),
    ("ITAR-cleared engineer", ["ITAR-Authorized"]),
    ("Anyone ('Everyone' group)", ["Everyone"]),
    ("Groups setting missing", None),          # the API forgot to set it: must see nothing
]


def visible(db, groups):
    with db.transaction(readonly=True) as tx:   # rolled back at the end: nothing is changed
        tx.execute("SET LOCAL ROLE app_reader")
        if groups is not None:
            tx.execute("SELECT set_config('app.user_groups', :g, true)", {"g": ",".join(groups)})
        docs = tx.execute("SELECT doc_number, revision FROM documents ORDER BY 1, 2").rows
        n_chunks = tx.execute("SELECT count(*) FROM chunks").rows[0][0]
        return [f"{d} {r}" for d, r in docs], n_chunks


def main():
    db = db_from_env()
    print(f"Database mode: {db.mode}")
    for label, groups in CASES:
        names, n_chunks = visible(db, groups)
        print(f"\n{label}  groups={groups}")
        print(f"  sees {len(names)} document(s), {n_chunks} chunk(s)")
        for n in names:
            print(f"    - {n}")


if __name__ == "__main__":
    main()
