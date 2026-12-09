"""
Step 7 of the worker: write to Aurora.

The SQL lives here; HOW it reaches Aurora (Data API locally, IAM-auth as
ingest_svc in ECS) is decided by db.py. Every method takes a transaction `tx`
from `db.transaction()`, so a whole document is written all-or-nothing.

Arrays and vectors are passed as text and CAST in SQL. That works in both modes
(the Data API has no array or vector parameter types).
"""


def pg_text_array(items: list[str]) -> str:
    """['ENG-Design', 'QA'] -> '{"ENG-Design","QA"}', a Postgres array literal."""
    escaped = ['"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"' for s in items]
    return "{" + ",".join(escaped) + "}"


def pg_vector(values: list[float]) -> str:
    """[0.1, -0.2, ...] -> '[0.1,-0.2,...]', the pgvector text format."""
    return "[" + ",".join(f"{v:.7f}" for v in values) + "]"


class Store:
    def __init__(self, db):
        self.db = db

    def find_by_hash(self, tx, content_hash: str):
        rows = tx.execute("SELECT id, doc_number, revision FROM documents WHERE content_hash = :h",
                          {"h": content_hash}).rows
        return rows[0] if rows else None                  # (id, doc_number, revision)

    def add_path(self, tx, document_id: int, source_path: str):
        tx.execute("INSERT INTO document_paths (document_id, source_path) VALUES (:d, :p) "
                   "ON CONFLICT DO NOTHING", {"d": document_id, "p": source_path})

    def upsert_document(self, tx, *, meta, source_system, s3_key, content_hash,
                        groups, is_itar, embedding_model, last_modified) -> int:
        """
        One row per (doc_number, revision). If that revision was indexed before
        with different content, update it in place; the caller then replaces
        its chunks. Changing allowed_groups here fires the sync trigger.
        """
        rows = tx.execute(
            """
            INSERT INTO documents (doc_number, revision, title, part_numbers, release_status,
                                   source_system, s3_key, content_hash, allowed_groups, is_itar,
                                   embedding_model, last_modified)
            VALUES (:doc, :rev, :title, CAST(:parts AS text[]), :status,
                    :src, :key, :hash, CAST(:groups AS text[]), :itar,
                    :model, CAST(:modified AS timestamptz))
            ON CONFLICT (doc_number, revision) DO UPDATE SET
                title = EXCLUDED.title, part_numbers = EXCLUDED.part_numbers,
                release_status = EXCLUDED.release_status, s3_key = EXCLUDED.s3_key,
                content_hash = EXCLUDED.content_hash, allowed_groups = EXCLUDED.allowed_groups,
                is_itar = EXCLUDED.is_itar, embedding_model = EXCLUDED.embedding_model,
                last_modified = EXCLUDED.last_modified, indexed_at = now()
            RETURNING id
            """,
            {"doc": meta.doc_number, "rev": meta.revision, "title": meta.title,
             "parts": pg_text_array(meta.part_numbers), "status": meta.release_status,
             "src": source_system, "key": s3_key, "hash": content_hash,
             "groups": pg_text_array(groups), "itar": is_itar,
             "model": embedding_model, "modified": last_modified},
        ).rows
        return rows[0][0]

    def replace_chunks(self, tx, document_id: int, chunks, vectors):
        tx.execute("DELETE FROM chunks WHERE document_id = :d", {"d": document_id})
        for chunk, vec in zip(chunks, vectors):
            # allowed_groups is not passed: the chunks_inherit_groups trigger copies it
            # from the parent document, so the worker cannot get it wrong.
            tx.execute(
                "INSERT INTO chunks (document_id, chunk_index, page, content, embedding) "
                "VALUES (:d, :i, :p, :c, CAST(:e AS vector))",
                {"d": document_id, "i": chunk.index, "p": chunk.page,
                 "c": chunk.content, "e": pg_vector(vec)},
            )

    def replace_material_rows(self, tx, document_id: int, rows):
        tx.execute("DELETE FROM material_properties WHERE source_doc_id = :d", {"d": document_id})
        for material, condition, prop, value, unit in rows:
            tx.execute(
                "INSERT INTO material_properties (source_doc_id, material, condition, property, value, unit, "
                "allowed_groups) SELECT :d, :m, :c, :p, CAST(:v AS numeric), :u, allowed_groups "
                "FROM documents WHERE id = :d",
                {"d": document_id, "m": material, "c": condition, "p": prop, "v": str(value), "u": unit},
            )

    def supersede_older(self, tx, doc_number: str, revision: str) -> int:
        """When a Released revision arrives, mark lower revisions Superseded."""
        return tx.execute(
            "UPDATE documents SET release_status = 'Superseded' "
            "WHERE doc_number = :doc AND revision < :rev AND release_status <> 'Superseded'",
            {"doc": doc_number, "rev": revision}).rowcount
