"""Persistent watermarks, RAG oplog, and replica path helpers for MarvinOS Fleet Sync.

Lives in a small standalone SQLite DB (``sync_state.db``) so writing sync cursors
and RAG oplog entries never contends with ``fsi.db`` indexing transactions.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_SAFE_RE = re.compile(r"[^a-zA-Z0-9_-]")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def indexer_data_dir() -> Path:
    # Databases live under /var/lib (root:marvinos, 0750, marvinos write ACL), never inside a user's home.
    return Path(os.environ.get("INDEXER_DATA_DIR", "/var/lib/marvinos/indexer"))


def replicas_dir() -> Path:
    return Path(os.environ.get("MARVINOS_REPLICAS_DIR", str(indexer_data_dir() / "replicas")))


def sync_state_db_path() -> Path:
    return Path(os.environ.get("MARVINOS_SYNC_STATE_DB", str(indexer_data_dir() / "sync_state.db")))


def safe_id(raw: str) -> str:
    return _SAFE_RE.sub("_", (raw or "").strip())[:64]


def replica_db_path(node_id: str) -> Path:
    sid = safe_id(node_id)
    if not sid:
        raise ValueError("Invalid node_id for replica path")
    return replicas_dir() / f"{sid}.db"


def list_replica_dbs() -> list[tuple[str, Path]]:
    """Return ``[(node_id, path), ...]`` for all local SQLite peer replicas."""
    rdir = replicas_dir()
    if not rdir.is_dir():
        return []
    out: list[tuple[str, Path]] = []
    for p in sorted(rdir.glob("*.db")):
        if p.is_file() and not p.name.startswith("."):
            out.append((p.stem, p))
    return out


class SyncStateStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or sync_state_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    def _init(self) -> None:
        with _LOCK, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rag_oplog (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    collection TEXT NOT NULL,
                    op TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_rag_oplog_col_seq
                    ON rag_oplog(collection, seq);

                CREATE TABLE IF NOT EXISTS sql_cursors (
                    node_id TEXT PRIMARY KEY,
                    last_seq INTEGER NOT NULL DEFAULT 0,
                    last_id INTEGER NOT NULL DEFAULT 0,
                    bootstrapped INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rag_cursors (
                    peer_url TEXT NOT NULL,
                    collection TEXT NOT NULL,
                    last_seq INTEGER NOT NULL DEFAULT 0,
                    bootstrapped INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (peer_url, collection)
                );

                CREATE TABLE IF NOT EXISTS sync_kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    # --- RAG oplog ---

    def record_rag_op(self, collection: str, op: str, document_id: str) -> int:
        col = (collection or "").strip()
        doc = (document_id or "").strip()
        if not col or not doc:
            return 0
        with _LOCK, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO rag_oplog(collection, op, document_id, updated_at) VALUES (?, ?, ?, ?)",
                (col, op.strip().lower(), doc, _utc_now()),
            )
            return int(cur.lastrowid or 0)

    def rag_watermark(self, collection: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM rag_oplog WHERE collection = ?",
                ((collection or "").strip(),),
            ).fetchone()
            return int(row["m"] or 0) if row else 0

    def all_rag_watermarks(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT collection, MAX(seq) AS m FROM rag_oplog GROUP BY collection"
            ).fetchall()
            return {str(r["collection"]): int(r["m"] or 0) for r in rows}

    def rag_ops_since(
        self, collection: str, since_seq: int = 0, limit: int = 200
    ) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 2000))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT seq, collection, op, document_id, updated_at "
                "FROM rag_oplog WHERE collection = ? AND seq > ? "
                "ORDER BY seq ASC LIMIT ?",
                ((collection or "").strip(), int(since_seq), lim),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- SQL cursors ---

    def get_sql_cursor(self, node_id: str) -> tuple[int, int, bool]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_seq, last_id, bootstrapped FROM sql_cursors WHERE node_id = ?",
                (safe_id(node_id),),
            ).fetchone()
            if not row:
                return 0, 0, False
            return int(row["last_seq"]), int(row["last_id"]), bool(row["bootstrapped"])

    def set_sql_cursor(
        self, node_id: str, last_seq: int, last_id: int, *, bootstrapped: bool = True
    ) -> None:
        with _LOCK, self._connect() as conn:
            conn.execute(
                "INSERT INTO sql_cursors(node_id, last_seq, last_id, bootstrapped, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(node_id) DO UPDATE SET "
                "last_seq = excluded.last_seq, last_id = excluded.last_id, "
                "bootstrapped = excluded.bootstrapped, updated_at = excluded.updated_at",
                (safe_id(node_id), int(last_seq), int(last_id), 1 if bootstrapped else 0, _utc_now()),
            )

    # --- RAG pull cursors ---

    def get_rag_cursor(self, peer_url: str, collection: str) -> tuple[int, bool]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_seq, bootstrapped FROM rag_cursors WHERE peer_url = ? AND collection = ?",
                ((peer_url or "").strip().rstrip("/"), (collection or "").strip()),
            ).fetchone()
            if not row:
                return 0, False
            return int(row["last_seq"]), bool(row["bootstrapped"])

    def set_rag_cursor(
        self, peer_url: str, collection: str, last_seq: int, *, bootstrapped: bool = True
    ) -> None:
        with _LOCK, self._connect() as conn:
            conn.execute(
                "INSERT INTO rag_cursors(peer_url, collection, last_seq, bootstrapped, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(peer_url, collection) DO UPDATE SET "
                "last_seq = excluded.last_seq, bootstrapped = excluded.bootstrapped, "
                "updated_at = excluded.updated_at",
                (
                    (peer_url or "").strip().rstrip("/"),
                    (collection or "").strip(),
                    int(last_seq),
                    1 if bootstrapped else 0,
                    _utc_now(),
                ),
            )

    # --- Generic KV ---

    def get_kv(self, key: str, default: str = "") -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM sync_kv WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_kv(self, key: str, value: str) -> None:
        with _LOCK, self._connect() as conn:
            conn.execute(
                "INSERT INTO sync_kv(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, str(value), _utc_now()),
            )


def safe_record_rag_op(collection: str, op: str, document_id: str) -> None:
    """Best-effort oplog write; never breaks indexing if sync_state.db is unavailable."""
    try:
        SyncStateStore().record_rag_op(collection, op, document_id)
    except Exception:
        pass
