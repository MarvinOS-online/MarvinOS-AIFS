import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common.db import FSIRepository, SCHEMA_VERSION, utc_now  # noqa: E402
from marvinos_common import fleet_sync_state as fss  # noqa: E402


def _insert_file(repo: FSIRepository, path: str, filename: str, summary: str = "") -> None:
    now = utc_now()
    with repo.connect() as conn:
        conn.execute(
            """
            INSERT INTO files(
                path, root, filename, extension, mime_type, size,
                modified_time, sha256, content_type, summary, fact_card_fts,
                processing_status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                path,
                "/home/test",
                filename,
                ".txt",
                "text/plain",
                123,
                now,
                "a" * 64,
                "text",
                summary,
                summary,
                "indexed",
                now,
            ),
        )


def test_schema_v8_sync_seq_triggers_and_replica_apply(tmp_path):
    src_db = tmp_path / "src.db"
    rep_db = tmp_path / "replicas" / "nodeA.db"
    rep_db.parent.mkdir(parents=True, exist_ok=True)

    src = FSIRepository(src_db)
    src.init_db()
    assert SCHEMA_VERSION == 11

    _insert_file(src, "/home/test/a.txt", "a.txt", "quantum propulsion notes")
    _insert_file(src, "/home/test/b.txt", "b.txt", "budget spreadsheet 2026")

    seq1, id1 = src.current_sync_cursor()
    assert seq1 >= 2
    assert id1 >= 2

    # Export delta page 1 (limit 1), then page 2
    p1 = src.export_delta_rows(since_seq=0, after_id=0, limit=1)
    assert len(p1) == 1
    assert p1[0]["filename"] == "a.txt"
    assert p1[0]["sync_seq"] == 1

    p2 = src.export_delta_rows(since_seq=p1[0]["sync_seq"], after_id=p1[0]["id"], limit=10)
    assert len(p2) == 1
    assert p2[0]["filename"] == "b.txt"
    assert p2[0]["sync_seq"] == 2

    # Updating a row bumps sync_seq without recursion
    with src.connect() as conn:
        conn.execute("UPDATE files SET summary = ? WHERE path = ?", ("updated quantum notes", "/home/test/a.txt"))
    p3 = src.export_delta_rows(since_seq=p2[-1]["sync_seq"], after_id=p2[-1]["id"], limit=10)
    assert len(p3) == 1
    assert p3[0]["path"] == "/home/test/a.txt"
    assert p3[0]["sync_seq"] == 3

    # Apply all deltas to a replica DB and confirm FTS5 + exact sync_seq preservation
    rep = FSIRepository(rep_db)
    rep.init_db()
    rep.mark_as_replica("nodeA")
    assert rep.apply_replica_rows(p1 + p2) == 2
    assert rep.apply_replica_rows(p3) == 1

    rseq, _ = rep.current_sync_cursor()
    assert rseq == 3

    # FTS5 triggers fired on replica!
    with rep.connect() as conn:
        fts_hits = conn.execute(
            "SELECT f.filename, f.summary, s.sync_seq "
            "FROM files_fts "
            "JOIN files f ON f.id = files_fts.rowid "
            "JOIN file_sync_seq s ON s.file_id = f.id "
            "WHERE files_fts MATCH 'quantum'"
        ).fetchall()
    assert len(fts_hits) == 1
    assert fts_hits[0]["filename"] == "a.txt"
    assert fts_hits[0]["summary"] == "updated quantum notes"
    assert fts_hits[0]["sync_seq"] == 3


def test_sync_state_store_oplog_and_cursors(tmp_path):
    store = fss.SyncStateStore(tmp_path / "sync_state.db")
    s1 = store.record_rag_op("marvinos_bb", "upsert", "doc-1")
    s2 = store.record_rag_op("marvinos_bb", "upsert", "doc-2")
    s3 = store.record_rag_op("marvinos_bb", "delete", "doc-1")
    assert s1 < s2 < s3
    assert store.rag_watermark("marvinos_bb") == s3

    ops = store.rag_ops_since("marvinos_bb", since_seq=s1, limit=10)
    assert [o["document_id"] for o in ops] == ["doc-2", "doc-1"]
    assert [o["op"] for o in ops] == ["upsert", "delete"]

    store.set_sql_cursor("omen01", 42, 99, bootstrapped=True)
    assert store.get_sql_cursor("omen01") == (42, 99, True)

    store.set_rag_cursor("https://omen:8443", "marvinos_omen01", 17, bootstrapped=True)
    assert store.get_rag_cursor("https://omen:8443", "marvinos_omen01") == (17, True)


def test_rag_sync_never_overwrites_populated_or_huge_collection(tmp_path, monkeypatch):
    monkeypatch.setenv("INDEXER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MARVINOS_FLEET_DIR", str(tmp_path / "fleet"))
    monkeypatch.setenv("MARVINOS_MODE", "full")

    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "fleet_sync_main",
        Path(__file__).resolve().parents[2] / "fleet_sync" / "main.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    daemon = mod.FleetSyncDaemon.__new__(mod.FleetSyncDaemon)
    daemon.store = mod.fleet_sync_state.SyncStateStore(tmp_path / "sync_state.db")
    calls = []
    daemon._pull_rag_snapshot = lambda *a, **kw: calls.append(("snapshot", a)) or True
    daemon._scroll_rag_merge = lambda *a, **kw: calls.append(("scroll", a))

    # Case 1: local collection ALREADY populated (multi-writer thin collection) -> MUST NOT snapshot
    daemon._local_qdrant_points_count = lambda col: 500
    daemon._sync_rag_collection(
        "marvinos_thin1", "marvinos_thin1", 10, 800, {"url": "https://p100:8443", "name": "p100"}, {}
    )
    assert calls[-1][0] == "scroll"

    # Case 2: local empty, peer > RAG_SNAPSHOT_MAX_POINTS -> MUST scroll instead of blocking snapshot
    daemon._local_qdrant_points_count = lambda col: 0
    daemon._sync_rag_collection(
        "marvinos_files",
        "marvinos_bb",
        10,
        mod.RAG_SNAPSHOT_MAX_POINTS + 1000,
        {"url": "https://bb:8443", "name": "Blackbox"},
        {},
    )
    assert calls[-1][0] == "scroll"

    # Case 3: local empty, small peer collection -> fast native snapshot allowed
    daemon._local_qdrant_points_count = lambda col: 0
    daemon._sync_rag_collection(
        "marvinos_small",
        "marvinos_small",
        5,
        200,
        {"url": "https://omen:8443", "name": "omen"},
        {},
    )
    assert calls[-1][0] == "snapshot"

