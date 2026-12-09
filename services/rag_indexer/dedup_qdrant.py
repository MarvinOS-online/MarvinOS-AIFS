"""Deduplicate Qdrant to one canonical document_id per active sha256.

Usage:
    python3 services/rag_indexer/dedup_qdrant.py --dry-run
    sudo python3 services/rag_indexer/dedup_qdrant.py --apply
"""
from __future__ import annotations

import argparse
import collections
import logging
import os
import sqlite3
import sys
from pathlib import Path

_COMMON_ROOT = Path(__file__).resolve().parents[1] / "common"
if _COMMON_ROOT.is_dir():
    sys.path.insert(0, str(_COMMON_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import httpx
from marvinos_common.config import get_settings
from main import QdrantClient


def _load_env_defaults() -> None:
    for env_path in (Path("/etc/marvinos/system.env"), Path("/etc/marvinos/native.env")):
        if not env_path.is_file():
            continue
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
        except OSError:
            pass
    for db_dir in (Path("/var/lib/marvinos/indexer"), Path("/opt/MarvinOS_Data/indexer")):
        if "FSI_DB_PATH" not in os.environ and (db_dir / "fsi.db").is_file():
            os.environ["FSI_DB_PATH"] = str(db_dir / "fsi.db")
        if "FSI_DATA_DIR" not in os.environ and db_dir.is_dir():
            os.environ["FSI_DATA_DIR"] = str(db_dir)
    if "QDRANT_URI" not in os.environ:
        os.environ["QDRANT_URI"] = "http://127.0.0.1:6333"


def _qdrant_points_count(settings) -> int | None:
    headers = {}
    if settings.qdrant_api_key:
        headers["api-key"] = settings.qdrant_api_key
    try:
        with httpx.Client(timeout=15.0) as client:
            r = client.get(
                f"{settings.qdrant_uri.rstrip('/')}/collections/{settings.qdrant_collection}",
                headers=headers,
            )
            if r.status_code == 200:
                return (r.json().get("result") or {}).get("points_count")
    except Exception:
        pass
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="Prune duplicate sha256 documents from Qdrant.")
    ap.add_argument("--apply", action="store_true", help="Apply SQLite relink and Qdrant deletes.")
    ap.add_argument("--dry-run", action="store_true", help="Report counts without changing anything.")
    ap.add_argument("--batch-size", type=int, default=256)
    args = ap.parse_args()
    apply = bool(args.apply) and not bool(args.dry_run)

    _load_env_defaults()
    settings = get_settings()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    log = logging.getLogger("dedup_qdrant")
    qdrant = QdrantClient(
        settings.qdrant_uri,
        settings.qdrant_api_key,
        settings.qdrant_collection,
    )

    before_points = _qdrant_points_count(settings)
    print(f"DB: {settings.db_path}")
    print(f"Qdrant collection: {settings.qdrant_collection} (points before: {before_points})")

    uri = f"file:{settings.db_path}?immutable=1" if not apply else str(settings.db_path)
    conn = sqlite3.connect(uri, uri=not apply, timeout=60)
    conn.row_factory = sqlite3.Row

    rows = conn.execute(
        """
        SELECT id, sha256, qdrant_document_id, COALESCE(hidden_duplicate, 0) AS hd, modified_time
        FROM files
        WHERE deleted = 0
          AND parent_id IS NULL
          AND rag_status = 'indexed'
          AND sha256 IS NOT NULL AND sha256 != ''
          AND qdrant_document_id IS NOT NULL AND qdrant_document_id != ''
        ORDER BY sha256, hd ASC, modified_time DESC, id ASC
        """
    ).fetchall()

    by_sha: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
    for r in rows:
        by_sha[str(r["sha256"])].append(r)

    updates: list[tuple[str, int]] = []
    redundant_docs: set[str] = set()
    kept_docs: set[str] = set()
    dup_groups = 0

    for sha, grp in by_sha.items():
        canonical_doc = str(grp[0]["qdrant_document_id"])
        kept_docs.add(canonical_doc)
        if len(grp) < 2:
            continue
        changed_in_group = False
        for r in grp[1:]:
            doc = str(r["qdrant_document_id"])
            if doc != canonical_doc:
                updates.append((canonical_doc, int(r["id"])))
                redundant_docs.add(doc)
                changed_in_group = True
        if changed_in_group:
            dup_groups += 1

    redundant_docs -= kept_docs
    print(
        f"Active RAG-indexed rows: {len(rows)} | unique sha256: {len(by_sha)} | "
        f"dup groups to collapse: {dup_groups} | rows to relink: {len(updates)} | "
        f"Qdrant doc_ids to delete: {len(redundant_docs)}"
    )

    if not apply:
        print("Dry run only. Pass --apply to relink SQLite rows and delete redundant Qdrant docs.")
        return 0

    if not qdrant.healthy():
        print("ERROR: Qdrant is not healthy; aborting.", file=sys.stderr)
        return 1

    # 1) Relink SQLite rows first so nothing references the redundant doc_ids.
    with conn:
        conn.executemany(
            "UPDATE files SET qdrant_document_id = ? WHERE id = ?",
            updates,
        )
    print(f"Relinked {len(updates)} SQLite rows to canonical qdrant_document_id.")

    # 2) Batch-delete redundant document_ids from Qdrant.
    doc_list = sorted(redundant_docs)
    bs = max(1, int(args.batch_size))
    deleted = 0
    for off in range(0, len(doc_list), bs):
        batch = doc_list[off : off + bs]
        qdrant.delete_by_document_ids(batch, batch_size=bs)
        deleted += len(batch)
        if deleted % 2048 == 0 or deleted == len(doc_list):
            print(f"  deleted {deleted}/{len(doc_list)} redundant Qdrant document_ids...")

    after_points = _qdrant_points_count(settings)
    print(f"Done. Qdrant points: {before_points} -> {after_points}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
