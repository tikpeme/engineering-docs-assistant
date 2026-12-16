"""
Kestrel ingest worker: S3 documents -> permission-tagged, embedded chunks in Aurora.

For each file under the S3 prefix:
  1. look up its groups in the ACL manifest (no entry = no groups = nobody)
  2. SHA-256 hash it; an identical file already indexed is recorded as a duplicate path
  3. extract text (pypdf, Textract for scans, python-docx) or read Excel rows
  4. export-control scan: an ITAR marking REPLACES the groups with ITAR-Authorized
  5. pull metadata (doc number, revision, status, part numbers)
  6. chunk and embed with Bedrock Titan
  7. write everything to Aurora in one transaction

Two ways to run it:
  Queue mode (QUEUE_URL set; how it runs in ECS): long-poll SQS for "Object
  Created" events and process one file per message. The message is deleted only
  after the file is written, so a crash or error means SQS delivers it again;
  after 3 failed attempts it moves to the dead-letter queue.
  Full scan (no QUEUE_URL, or --full-scan): walk every file under s-drive/ once.
  Used for the first load and as a backfill; duplicates cost nothing.

Run locally (reads the real S3 bucket, writes through the RDS Data API):
    python services/ingest/worker.py                       # full scan
    QUEUE_URL=<url> python services/ingest/worker.py       # queue mode, Ctrl+C to stop
In ECS it runs with DB_MODE=iam and connects as ingest_svc (see db.py).

Dry run (reads ./sample-s-drive, calls no AWS service, prints what it would do):
    python services/ingest/worker.py --dry-run
"""

import argparse
import hashlib
import io
import json
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path, PurePosixPath

import boto3
from openpyxl import load_workbook

from chunking import chunk_pages
from extract import extract_text
from metadata import DocMeta, apply_export_control, extract_metadata

REGION = os.environ.get("AWS_REGION", "us-east-2")
PREFIX = "s-drive/"
MANIFEST_NAME = "acl_manifest.json"
EMBED_MODEL = "amazon.titan-embed-text-v2:0"
WAKE_ROUNDS = 6            # queue mode: rounds of waiting for a paused Aurora before giving up
WAKE_ROUND_SECONDS = 15


# ---------------------------------------------------------------------------
# Sources: where files come from (S3 for real runs, a local folder for dry runs)
# ---------------------------------------------------------------------------
class S3Source:
    def __init__(self, bucket: str):
        self.bucket = bucket
        self.s3 = boto3.client("s3", region_name=REGION)

    def read(self, rel: str) -> bytes:
        return self.s3.get_object(Bucket=self.bucket, Key=PREFIX + rel)["Body"].read()

    def list(self):
        """Yields (relative_path, last_modified as 'YYYY-MM-DD HH:MM:SS')."""
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=PREFIX):
            for obj in page.get("Contents", []):
                rel = obj["Key"][len(PREFIX):]
                if rel and rel != MANIFEST_NAME:
                    yield rel, obj["LastModified"].strftime("%Y-%m-%d %H:%M:%S")


class LocalSource:
    def __init__(self, root: str = "sample-s-drive"):
        self.root = Path(root)

    def read(self, rel: str) -> bytes:
        return (self.root / rel).read_bytes()

    def list(self):
        for f in sorted(self.root.rglob("*")):
            rel = f.relative_to(self.root).as_posix()
            if f.is_file() and rel != MANIFEST_NAME:
                yield rel, None


# ---------------------------------------------------------------------------
# AWS calls the pipeline needs
# ---------------------------------------------------------------------------
def make_textract_ocr(bucket: str):
    textract = boto3.client("textract", region_name=REGION)

    def ocr(rel: str):
        # Synchronous OCR handles single-page documents. Multi-page scans need the
        # async API (StartDocumentTextDetection + polling): a production TODO.
        resp = textract.detect_document_text(Document={"S3Object": {"Bucket": bucket, "Name": PREFIX + rel}})
        pages: dict[int, list[str]] = {}
        for block in resp["Blocks"]:
            if block["BlockType"] == "LINE":
                pages.setdefault(block.get("Page", 1), []).append(block["Text"])
        return [(p, "\n".join(lines)) for p, lines in sorted(pages.items())]

    return ocr


def make_embedder():
    bedrock = boto3.client("bedrock-runtime", region_name=REGION)

    def embed(text: str) -> list[float]:
        body = json.dumps({"inputText": text, "dimensions": 1024, "normalize": True})
        resp = bedrock.invoke_model(modelId=EMBED_MODEL, body=body)
        return json.loads(resp["body"].read())["embedding"]

    return embed


def dry_run_ocr(rel: str):
    return [(1, "[dry run: this scan would be sent to Textract]")]


# ---------------------------------------------------------------------------
# Excel: the structured path
# ---------------------------------------------------------------------------
def read_material_rows(data: bytes):
    ws = load_workbook(io.BytesIO(data), read_only=True).active
    rows = list(ws.iter_rows(values_only=True))
    header, body = rows[0], rows[1:]
    if [str(h).lower() for h in header] != ["material", "condition", "property", "value", "unit"]:
        raise ValueError(f"Unexpected material table header: {header}")
    return [r for r in body if r and r[0] is not None]


# ---------------------------------------------------------------------------
# The pipeline for one file
# ---------------------------------------------------------------------------
def process_file(rel, last_modified, source, manifest, store, ocr, embed, dry_run, report):
    data = source.read(rel)
    content_hash = hashlib.sha256(data).hexdigest()
    stem = PurePosixPath(rel).stem

    # 1. permissions from the manifest (default deny)
    groups = manifest.get(rel, [])

    # 2. dedupe
    if store:
        with store.db.transaction() as tx:
            existing = store.find_by_hash(tx, content_hash)
            if existing:
                doc_id, doc, rev = existing
                store.add_path(tx, doc_id, rel)
        if existing:
            print(f"  DUPLICATE of {doc} Rev {rev}: recorded path only, nothing re-embedded")
            report["duplicates"].append(rel)
            return
    elif content_hash in report["seen_hashes"]:
        print(f"  DUPLICATE of {report['seen_hashes'][content_hash]}: would record path only")
        report["duplicates"].append(rel)
        return
    report["seen_hashes"][content_hash] = rel

    # 3. extract
    if rel.lower().endswith(".xlsx"):
        rows = read_material_rows(data)
        text, pages, method = " ".join(str(c) for r in rows for c in r), None, "excel-rows"
    else:
        pages, method = extract_text(rel, data, ocr)
        text = "\n".join(t for _, t in pages)

    # 4. export control (content beats folder)
    groups, is_itar, phrase = apply_export_control(text, groups)
    if is_itar and manifest.get(rel, []) != groups:
        msg = f"ITAR marking '{phrase}' in {rel}: groups {manifest.get(rel, [])} -> {groups}"
        print(f"  [REVIEW] {msg}")
        report["itar_overrides"].append(msg)

    # 5. metadata
    meta = extract_metadata(text, stem) if pages is not None else DocMeta(stem, "-", stem)
    print(f"  {meta.doc_number} Rev {meta.revision} | {meta.release_status} | via {method} | groups {groups}")

    # 6. chunk + embed
    chunks = chunk_pages(pages, meta.doc_number, meta.revision, meta.title) if pages is not None else []
    vectors = [embed(c.content) for c in chunks] if (chunks and not dry_run) else []
    if chunks:
        print(f"  {len(chunks)} chunk(s); first starts: {chunks[0].content[:90]!r}")

    if dry_run:
        report["documents"] += 1
        return

    # 7. write, all or nothing (the transaction rolls back if anything fails)
    with store.db.transaction() as tx:
        doc_id = store.upsert_document(
            tx, meta=meta, source_system="S-Drive", s3_key=PREFIX + rel, content_hash=content_hash,
            groups=groups, is_itar=is_itar,
            embedding_model=EMBED_MODEL if chunks else "none", last_modified=last_modified)
        store.add_path(tx, doc_id, rel)
        if pages is None:
            store.replace_material_rows(tx, doc_id, rows)
        else:
            store.replace_chunks(tx, doc_id, chunks, vectors)
        if meta.release_status == "Released":
            n = store.supersede_older(tx, meta.doc_number, meta.revision)
            if n:
                print(f"  marked {n} older revision(s) of {meta.doc_number} as Superseded")
    report["documents"] += 1


# ---------------------------------------------------------------------------
# Queue mode: one S3 event per message
# ---------------------------------------------------------------------------
def load_manifest(source) -> dict:
    return {e["path"]: e["groups"] for e in json.loads(source.read(MANIFEST_NAME))}


def new_report():
    return {"documents": 0, "duplicates": [], "itar_overrides": [], "failed": [], "seen_hashes": {}}


def parse_event(body: str, bucket: str):
    """
    Returns (rel, last_modified) for a document we should process, or None for
    an event we should drop (another bucket, outside s-drive/, the manifest, a folder).
    EventBridge S3 events carry the key as uploaded (no URL encoding to undo).
    """
    event = json.loads(body)
    detail = event["detail"]
    key = detail["object"]["key"]
    if detail["bucket"]["name"] != bucket or not key.startswith(PREFIX):
        return None
    rel = key[len(PREFIX):]
    if not rel or rel.endswith("/") or rel == MANIFEST_NAME:
        return None
    when = datetime.strptime(event["time"], "%Y-%m-%dT%H:%M:%SZ")
    return rel, when.strftime("%Y-%m-%d %H:%M:%S")


def process_with_wake_wait(rel, last_modified, source, store, ocr, embed):
    """
    A paused Aurora is not the file's fault, so it must not use up one of the
    message's 3 attempts. db.py gives up after ~30 s (sized for the API, where a
    user is waiting); the worker has no one waiting, so it keeps trying for a few
    minutes, well inside the 15-minute visibility timeout.
    """
    from db import DatabaseWaking
    for round_ in range(1, WAKE_ROUNDS + 1):
        try:
            process_file(rel, last_modified, source, load_manifest(source), store,
                         ocr, embed, False, new_report())
            return
        except DatabaseWaking:
            if round_ == WAKE_ROUNDS:
                raise
            print(f"  Aurora still waking; waiting {WAKE_ROUND_SECONDS:.0f} s (round {round_}/{WAKE_ROUNDS})")
            time.sleep(WAKE_ROUND_SECONDS)


def consume(queue_url, bucket, source, store, ocr, embed):
    sqs = boto3.client("sqs", region_name=REGION)

    # ECS sends SIGTERM when it scales the service in or deploys a new version.
    # Finish the current file, then stop asking for more. If ECS kills us before
    # we finish (stopTimeout), the undeleted message is simply delivered again.
    stopping = {"now": False}

    def stop(signum, _frame):
        print(f"Signal {signum}: finishing the current file, then exiting")
        stopping["now"] = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    print(f"Polling {queue_url}")
    while not stopping["now"]:
        resp = sqs.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=1,               # one file at a time: Textract + Titan are the slow part
            WaitTimeSeconds=20,                  # long polling: wait up to 20 s instead of returning empty
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        for msg in resp.get("Messages", []):
            attempt = msg.get("Attributes", {}).get("ApproximateReceiveCount", "?")
            try:
                parsed = parse_event(msg["Body"], bucket)
                if parsed is None:
                    print("Skipped an event that is not a document under s-drive/")
                else:
                    rel, last_modified = parsed
                    print(f"\n{rel} (attempt {attempt})")
                    process_with_wake_wait(rel, last_modified, source, store, ocr, embed)
            except Exception as e:
                # Do NOT delete: the message reappears after the visibility timeout,
                # and after 3 receives SQS moves it to the dead-letter queue.
                print(f"  FAILED (attempt {attempt}): {e!r}; left in the queue for retry")
                continue
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])
            print("  done; message deleted")
    print("Stopped polling")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="local files only, no AWS calls")
    parser.add_argument("--full-scan", action="store_true", help="scan every file even if QUEUE_URL is set")
    args = parser.parse_args()

    if args.dry_run:
        source, store, ocr, embed = LocalSource(), None, dry_run_ocr, None
        manifest_list = json.loads((Path("sample-s-drive") / MANIFEST_NAME).read_text())
    else:
        from db import db_from_env
        from store import Store
        try:
            bucket = os.environ["DOCS_BUCKET"]
            store = Store(db_from_env())             # DB_MODE picks Data API or IAM auth
        except KeyError as missing:
            sys.exit(f"Missing environment variable {missing}. See the README for setup.")
        print(f"Database mode: {store.db.mode}")
        source = S3Source(bucket)
        ocr, embed = make_textract_ocr(bucket), make_embedder()

        queue_url = os.environ.get("QUEUE_URL")
        if queue_url and not args.full_scan:
            consume(queue_url, bucket, source, store, ocr, embed)
            return
        manifest_list = json.loads(source.read(MANIFEST_NAME))

    manifest = {e["path"]: e["groups"] for e in manifest_list}
    report = new_report()

    for rel, last_modified in source.list():
        print(f"\n{rel}")
        try:
            process_file(rel, last_modified, source, manifest, store, ocr, embed, args.dry_run, report)
        except Exception as e:                       # one bad file must not stop the batch
            print(f"  FAILED: {e}")
            report["failed"].append(rel)

    print("\n=== Summary ===")
    print(f"Indexed:    {report['documents']}")
    print(f"Duplicates: {len(report['duplicates'])} {report['duplicates']}")
    print(f"ITAR overrides needing review: {len(report['itar_overrides'])}")
    for m in report["itar_overrides"]:
        print(f"  - {m}")
    print(f"Failed:     {len(report['failed'])} {report['failed']}")
    sys.exit(1 if report["failed"] else 0)   # non-zero tells ECS (and later CI) the run had failures


if __name__ == "__main__":
    main()
