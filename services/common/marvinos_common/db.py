from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

try:
    import numpy as _np
except ImportError:  # pragma: no cover - optional speedup
    _np = None

SEGMENT_PATH_MARKER = "::marvinos/part/"

SCHEMA_VERSION = 11
FACT_CARD_FUZZY_THRESHOLD = 0.9
# After this many failed processing attempts a file is no longer requeued on scan.
PROCESSING_FAILURE_LIMIT = 9
# Errors that can never succeed on retry (corrupt or non-raster input).
_PERMANENT_PROCESSING_ERROR_MARKERS = (
    "cannot identify image file",
    "image decode failed",
)


def is_permanent_processing_error(error: str | None) -> bool:
    text = (error or "").lower()
    return any(marker in text for marker in _PERMANENT_PROCESSING_ERROR_MARKERS)


# Interactive Search/Ask GPU yield: crash-safe lease + short idle grace.
INTERACTIVE_YIELD_LEASE_SEC = 20.0
INTERACTIVE_YIELD_GRACE_SEC = 3.0
INTERACTIVE_YIELD_REFRESH_SEC = 5.0

# Admission-control / GPU-busy waits — not real processing failures.
_ADMISSION_WAIT_ERROR_MARKERS = (
    "text concurrency wait on ",
    "vision exclusive wait on ",
    "fair-share wait on ",
    "peer fair-share",
    "fair-share limit",
    "fair-share exhausted",
)


def is_admission_wait_error(error: str | None) -> bool:
    """True when last_error is only a concurrency / fair-share wait message."""
    text = (error or "").lower()
    return any(marker in text for marker in _ADMISSION_WAIT_ERROR_MARKERS)


def segment_child_path(parent_path: str, part_index: int) -> str:
    return f"{parent_path}{SEGMENT_PATH_MARKER}{part_index}"


def is_segment_child_path(path: str) -> bool:
    return SEGMENT_PATH_MARKER in (path or "")


def parent_path_from_segment(path: str) -> str | None:
    if not is_segment_child_path(path):
        return None
    return path.split(SEGMENT_PATH_MARKER, 1)[0]


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return -1.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return -1.0
    return dot / ((na**0.5) * (nb**0.5))


_EMB_BLOB_DTYPE = "<f4"  # little-endian float32: 4 bytes per dimension


def encode_embedding(vec: Any) -> bytes:
    """Store embeddings as float32 BLOBs (512-d = 2 KB) instead of JSON text (~11 KB)."""
    if vec is None:
        return b""
    if _np is not None:
        return _np.asarray(vec, dtype=_np.float32).astype(_EMB_BLOB_DTYPE).tobytes()
    import struct

    vals = [float(x) for x in vec]
    return struct.pack(f"<{len(vals)}f", *vals)


def decode_embedding(raw: Any) -> list[float]:
    """Return an embedding as a list of floats; accepts float32 BLOBs and legacy JSON text."""
    if raw is None:
        return []
    if isinstance(raw, (bytes, bytearray, memoryview)):
        blob = bytes(raw)
        if _np is not None:
            return _np.frombuffer(blob, dtype=_EMB_BLOB_DTYPE).tolist()
        import struct

        return list(struct.unpack(f"<{len(blob) // 4}f", blob))
    if isinstance(raw, str):
        try:
            vals = json.loads(raw or "[]")
        except json.JSONDecodeError:
            return []
        return vals if isinstance(vals, list) else []
    return list(raw) if isinstance(raw, (list, tuple)) else []


def _parse_unit_embedding(raw: Any) -> Any:
    """Parse a float32 BLOB, JSON string, or sequence of floats into a unit-norm vector.

    Returns a 1-D float32 numpy array when numpy is available, or a
    normalized list[float] otherwise. Returns None if empty or zero-norm.
    """
    if raw is None:
        return None
    if isinstance(raw, (bytes, bytearray, memoryview)):
        if not bytes(raw):
            return None
        if _np is not None:
            arr = _np.frombuffer(bytes(raw), dtype=_EMB_BLOB_DTYPE).astype(_np.float32)
            if arr.ndim != 1 or arr.size == 0:
                return None
            norm = float(_np.linalg.norm(arr))
            if norm <= 0.0 or not _np.isfinite(norm):
                return None
            return arr / norm
        raw = decode_embedding(raw)
    if _np is not None:
        if isinstance(raw, str):
            s = raw.strip()
            if not s or s == "[]":
                return None
            if s[0] == "[" and s[-1] == "]":
                s = s[1:-1]
            arr = _np.fromstring(s, sep=",", dtype=_np.float32)
        else:
            try:
                arr = _np.asarray(raw, dtype=_np.float32)
            except (TypeError, ValueError):
                return None
        if arr.ndim != 1 or arr.size == 0:
            return None
        norm = float(_np.linalg.norm(arr))
        if norm <= 0.0 or not _np.isfinite(norm):
            return None
        return arr / norm
    # Pure-Python fallback when numpy is unavailable.
    if isinstance(raw, str):
        try:
            vals = json.loads(raw or "[]")
        except json.JSONDecodeError:
            return None
    else:
        vals = raw
    if not isinstance(vals, list) or not vals:
        return None
    try:
        floats = [float(x) for x in vals]
    except (TypeError, ValueError):
        return None
    norm = sum(x * x for x in floats) ** 0.5
    if norm <= 0.0:
        return None
    return [x / norm for x in floats]


class _VisualEntityBucket:
    """In-memory normalized embedding index for one (kind, dim) bucket."""

    def __init__(self, dim: int, initial_capacity: int = 64) -> None:
        self.dim = dim
        self.entity_ids: list[str] = []
        self.seen: set[str] = set()
        self.count = 0
        if _np is not None:
            cap = max(64, int(initial_capacity))
            self.matrix = _np.empty((cap, dim), dtype=_np.float32)
            self.vectors: list[list[float]] = []
        else:
            self.matrix = None
            self.vectors = []

    def add(self, entity_id: str, unit_vec: Any) -> None:
        if not entity_id or entity_id in self.seen:
            return
        self.seen.add(entity_id)
        self.entity_ids.append(entity_id)
        if _np is not None and self.matrix is not None:
            if self.count >= self.matrix.shape[0]:
                new_cap = max(64, self.matrix.shape[0] * 2)
                grown = _np.empty((new_cap, self.dim), dtype=_np.float32)
                grown[: self.count] = self.matrix[: self.count]
                self.matrix = grown
            self.matrix[self.count] = unit_vec
            self.count += 1
        else:
            self.vectors.append(unit_vec)
            self.count += 1

    def best_match(
        self,
        unit_query: Any,
        exclude_ids: set[str] | None = None,
    ) -> tuple[str, float] | None:
        if self.count <= 0:
            return None
        skip = exclude_ids or set()
        if _np is not None and self.matrix is not None:
            scores = self.matrix[: self.count] @ unit_query
            best_id: str | None = None
            best_score = -1.0
            for idx, eid in enumerate(self.entity_ids):
                if eid in skip:
                    continue
                score = float(scores[idx])
                if score > best_score:
                    best_score = score
                    best_id = eid
            if best_id is None:
                return None
            return best_id, best_score
        best_id = None
        best_score = -1.0
        for eid, vec in zip(self.entity_ids, self.vectors):
            if eid in skip:
                continue
            score = sum(a * b for a, b in zip(unit_query, vec))
            if score > best_score:
                best_score = score
                best_id = eid
        if best_id is None:
            return None
        return best_id, best_score


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    root TEXT NOT NULL,
    filename TEXT NOT NULL,
    extension TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size INTEGER NOT NULL DEFAULT 0,
    created_time TEXT,
    modified_time TEXT NOT NULL,
    sha256 TEXT NOT NULL DEFAULT '',
    content_type TEXT NOT NULL DEFAULT 'unknown',
    extracted_text TEXT,
    summary TEXT,
    tags TEXT,
    image_description TEXT,
    fact_card TEXT,
    fact_card_fts TEXT,
    document_date TEXT,
    hidden_duplicate INTEGER NOT NULL DEFAULT 0,
    parent_id INTEGER,
    part_index INTEGER,
    processing_status TEXT NOT NULL DEFAULT 'discovered',
    processing_error TEXT,
    indexed_at TEXT,
    rag_status TEXT NOT NULL DEFAULT 'pending',
    qdrant_document_id TEXT,
    summary_prompt_version TEXT,
    vision_prompt_version TEXT,
    record_version INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_root ON files(root);
CREATE INDEX IF NOT EXISTS idx_files_filename ON files(filename);
CREATE INDEX IF NOT EXISTS idx_files_extension ON files(extension);
CREATE INDEX IF NOT EXISTS idx_files_mime ON files(mime_type);
CREATE INDEX IF NOT EXISTS idx_files_sha256 ON files(sha256);
CREATE INDEX IF NOT EXISTS idx_files_status ON files(processing_status);
CREATE INDEX IF NOT EXISTS idx_files_rag ON files(rag_status);
CREATE INDEX IF NOT EXISTS idx_files_deleted ON files(deleted);
CREATE INDEX IF NOT EXISTS idx_files_mtime ON files(modified_time);

CREATE VIRTUAL TABLE IF NOT EXISTS files_fts USING fts5(
    filename,
    fact_card_fts,
    content='files',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS files_ai AFTER INSERT ON files BEGIN
  INSERT INTO files_fts(rowid, filename, fact_card_fts)
  VALUES (
    new.id,
    new.filename,
    coalesce(new.fact_card_fts, '')
  );
END;

CREATE TRIGGER IF NOT EXISTS files_ad AFTER DELETE ON files BEGIN
  INSERT INTO files_fts(files_fts, rowid, filename, fact_card_fts)
  VALUES (
    'delete',
    old.id,
    old.filename,
    coalesce(old.fact_card_fts, '')
  );
END;

CREATE TRIGGER IF NOT EXISTS files_au AFTER UPDATE ON files BEGIN
  INSERT INTO files_fts(files_fts, rowid, filename, fact_card_fts)
  VALUES (
    'delete',
    old.id,
    old.filename,
    coalesce(old.fact_card_fts, '')
  );
  INSERT INTO files_fts(rowid, filename, fact_card_fts)
  VALUES (
    new.id,
    new.filename,
    coalesce(new.fact_card_fts, '')
  );
END;

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type TEXT NOT NULL,
    path TEXT NOT NULL,
    payload TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    available_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, available_at);

CREATE TABLE IF NOT EXISTS index_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visual_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id INTEGER NOT NULL,
    entity_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    label TEXT,
    bbox TEXT,
    embedding TEXT NOT NULL,
    quality REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(file_id) REFERENCES files(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_visual_entities_file ON visual_entities(file_id);
CREATE INDEX IF NOT EXISTS idx_visual_entities_entity ON visual_entities(entity_id);
CREATE INDEX IF NOT EXISTS idx_visual_entities_kind ON visual_entities(kind);

CREATE TABLE IF NOT EXISTS visual_entity_names (
    entity_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visual_entity_aliases (
    entity_id TEXT PRIMARY KEY,
    canonical_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS visual_entity_rejects (
    file_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    bbox TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    new_entity_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (file_id, kind, bbox, entity_id)
);

CREATE TABLE IF NOT EXISTS self_writes (
    path TEXT PRIMARY KEY,
    stamped_at TEXT NOT NULL,
    mtime_ns INTEGER,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_self_writes_expires ON self_writes(expires_at);

CREATE TABLE IF NOT EXISTS embedding_sidecars (
    sha256 TEXT PRIMARY KEY,
    sidecar_path TEXT NOT NULL,
    source_path TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    vector_size INTEGER NOT NULL DEFAULT 0,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


_FTS_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "then",
        "else",
        "when",
        "where",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "why",
        "how",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "am",
        "do",
        "does",
        "did",
        "doing",
        "have",
        "has",
        "had",
        "having",
        "can",
        "could",
        "would",
        "should",
        "may",
        "might",
        "must",
        "shall",
        "will",
        "to",
        "of",
        "in",
        "on",
        "at",
        "for",
        "from",
        "with",
        "as",
        "by",
        "about",
        "into",
        "over",
        "after",
        "before",
        "between",
        "through",
        "during",
        "above",
        "below",
        "up",
        "down",
        "out",
        "off",
        "again",
        "further",
        "once",
        "here",
        "there",
        "all",
        "any",
        "both",
        "each",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "no",
        "nor",
        "not",
        "only",
        "own",
        "same",
        "so",
        "than",
        "too",
        "very",
        "can",
        "will",
        "just",
        "should",
        "now",
        "please",
        "tell",
        "me",
        "my",
        "your",
        "our",
        "their",
        "this",
        "that",
        "these",
        "those",
        "according",
        "regarding",
        "using",
        "based",
        "give",
        "show",
        "find",
        "list",
        "explain",
        "describe",
        "summarize",
        "summary",
        # Conversational fillers (keep person/topic tokens for AND matching)
        "i",
        "you",
        "your",
        "yours",
        "we",
        "us",
        "ours",
        "mine",
        "know",
        "like",
        "something",
        "anything",
        "everything",
        "someone",
        "anyone",
        "everybody",
        "somebody",
        "really",
        "actually",
        "maybe",
        "perhaps",
        "also",
        "still",
        "already",
        "much",
        "many",
        "lot",
        "lots",
    }
)


def _fts_tokens(query: str) -> list[str]:
    """Extract searchable FTS tokens from a keyword or natural-language query."""
    parts = re.findall(r"[A-Za-z0-9][A-Za-z0-9_\-\.]{0,63}", query or "")
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        token = part.lower().strip("._-")
        if len(token) < 2 or token in _FTS_STOPWORDS:
            continue
        if token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out[:12]


def _sanitize_fact_card_for_fts(text: str | None) -> str:
    """Fact-card text for FTS with identity path/filename removed.

    Cards embed ``path:`` / ``filename:`` in the identity section. Indexing those
    made name queries match via the file's own name rather than subjects/keywords,
    and ``path: /home/<user>/...`` made username tokens match nearly everything.
    """
    if not text:
        return ""
    kept: list[str] = []
    for line in str(text).splitlines():
        lower = line.strip().lower()
        if lower.startswith("path:") or lower.startswith("filename:"):
            continue
        if re.search(r"(^|\s)path:\s*/", lower):
            continue
        if re.search(r"(^|\s)filename:\s*\S", lower):
            continue
        kept.append(line)
    blob = "\n".join(kept)
    # Drop absolute home paths so username tokens are not searchable via FTS.
    blob = re.sub(r"(?i)/(?:home|Users)/[^\s\"'\]\|]+", " ", blob)
    blob = re.sub(r"[ \t]{2,}", " ", blob)
    return blob.strip()


def _fact_card_subject_keyword_tokens(fact_card: str | None) -> set[str]:
    """Tokens from ``subjects:`` and ``keywords:`` lines only.

    Compound names like ``john.c.vincent`` are split on dots/underscores/hyphens
    so query tokens ``john`` + ``vincent`` can fuzzy-match at ≥90%.
    """
    if not fact_card:
        return set()
    out: set[str] = set()
    for line in str(fact_card).splitlines():
        lower = line.strip().lower()
        if not (lower.startswith("subjects:") or lower.startswith("keywords:")):
            continue
        _, _, rest = lower.partition(":")
        for tok in re.findall(r"[a-z0-9][a-z0-9_\-\.]{0,63}", rest):
            cleaned = tok.strip("._-")
            if len(cleaned) < 2:
                continue
            out.add(cleaned)
            for part in re.split(r"[._\-]+", cleaned):
                if len(part) >= 2:
                    out.add(part)
    return out


def _token_fuzzy_ratio(a: str, b: str) -> float:
    """Character similarity in [0, 1]; exact equality short-circuits to 1.0."""
    left = (a or "").lower()
    right = (b or "").lower()
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    return SequenceMatcher(None, left, right).ratio()


def _query_matches_fact_subjects_keywords(
    query_tokens: list[str] | tuple[str, ...] | set[str],
    fact_card: str | None,
    *,
    threshold: float = FACT_CARD_FUZZY_THRESHOLD,
) -> bool:
    """True when every query token fuzzy-matches a subject/keyword at ``threshold``."""
    toks = [t.lower() for t in query_tokens if t and len(t) >= 2]
    if not toks:
        return False
    words = _fact_card_subject_keyword_tokens(fact_card)
    if not words:
        return False
    for tok in toks:
        if any(_token_fuzzy_ratio(tok, w) >= threshold for w in words):
            continue
        return False
    return True


@dataclass
class FileRecord:
    id: Optional[int] = None
    path: str = ""
    root: str = ""
    filename: str = ""
    extension: str = ""
    mime_type: str = "application/octet-stream"
    size: int = 0
    created_time: Optional[str] = None
    modified_time: str = ""
    sha256: str = ""
    content_type: str = "unknown"
    extracted_text: Optional[str] = None
    summary: Optional[str] = None
    tags: Optional[str] = None
    image_description: Optional[str] = None
    fact_card: Optional[str] = None
    document_date: Optional[str] = None
    hidden_duplicate: int = 0
    parent_id: Optional[int] = None
    part_index: Optional[int] = None
    processing_status: str = "discovered"
    processing_error: Optional[str] = None
    indexed_at: Optional[str] = None
    rag_status: str = "pending"
    qdrant_document_id: Optional[str] = None
    summary_prompt_version: Optional[str] = None
    vision_prompt_version: Optional[str] = None
    record_version: int = 0
    deleted: int = 0
    updated_at: str = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "path": self.path,
            "root": self.root,
            "filename": self.filename,
            "extension": self.extension,
            "mime_type": self.mime_type,
            "size": self.size,
            "created_time": self.created_time,
            "modified_time": self.modified_time,
            "sha256": self.sha256,
            "content_type": self.content_type,
            "summary": self.summary,
            "tags": json.loads(self.tags) if self.tags else None,
            "image_description": self.image_description,
            "fact_card": self.fact_card,
            "document_date": self.document_date,
            "hidden_duplicate": bool(self.hidden_duplicate),
            "parent_id": self.parent_id,
            "part_index": self.part_index,
            "processing_status": self.processing_status,
            "processing_error": self.processing_error,
            "indexed_at": self.indexed_at,
            "rag_status": self.rag_status,
            "qdrant_document_id": self.qdrant_document_id,
            "summary_prompt_version": self.summary_prompt_version,
            "vision_prompt_version": self.vision_prompt_version,
            "record_version": int(self.record_version or 0),
            "deleted": bool(self.deleted),
            "updated_at": self.updated_at,
            "has_extracted_text": bool(self.extracted_text),
        }


@dataclass
class JobRecord:
    id: Optional[int] = None
    job_type: str = ""
    path: str = ""
    payload: Optional[str] = None
    status: str = "pending"
    attempts: int = 0
    max_attempts: int = 3
    last_error: Optional[str] = None
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    available_at: str = field(default_factory=utc_now)


class FSIRepository:
    """SQLite-backed Filesystem Index repository."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._ve_cache_lock = threading.RLock()
        self._ve_load_lock = threading.Lock()
        # kind -> {dim: _VisualEntityBucket}
        self._ve_cache: dict[str, dict[int, Any]] = {}
        self._yield_lock = threading.Lock()
        self._yield_holders = 0
        self._yield_refresh_stop = threading.Event()
        self._yield_refresh_thread: threading.Thread | None = None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=60, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def init_db(self) -> None:
        with self.connect() as conn:
            # Create base objects first. Column/FTS upgrades run next so older
            # databases never hit CREATE INDEX/TRIGGER against missing columns.
            conn.executescript(SCHEMA_SQL)
            self._ensure_file_columns(conn)
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            current = int(row["value"]) if row else 0
            if not row:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                current = SCHEMA_VERSION
            if current < 2:
                self._migrate_to_v2(conn)
            if current < 3:
                self._migrate_to_v3(conn)
            if current < 4:
                self._migrate_to_v4(conn)
            if current < 5:
                self._migrate_to_v5(conn)
            if current < 6:
                self._migrate_to_v6(conn)
            if current < 7:
                self._migrate_to_v7(conn)
            if current < 8:
                self._migrate_to_v8(conn)
            if current < 9:
                self._migrate_to_v9(conn)
            if current < 10:
                self._migrate_to_v10(conn)
            if current < 11:
                self._migrate_to_v11(conn)
            if current < SCHEMA_VERSION:
                conn.execute(
                    "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                    (str(SCHEMA_VERSION),),
                )
            else:
                # Keep FTS shape correct even if schema_version was already bumped.
                self._ensure_yaml_fts(conn)
                self._ensure_visual_entities(conn)
                self._ensure_visual_entity_names(conn)
                self._ensure_visual_entity_aliases(conn)
                self._ensure_visual_entity_rejects(conn)
                self._ensure_self_writes(conn)
                self._ensure_sync_tracking(conn)

    def _ensure_file_columns(self, conn: sqlite3.Connection) -> None:
        cols = self._table_columns(conn, "files")
        for col, ddl in (
            ("fact_card", "ALTER TABLE files ADD COLUMN fact_card TEXT"),
            ("fact_card_fts", "ALTER TABLE files ADD COLUMN fact_card_fts TEXT"),
            ("document_date", "ALTER TABLE files ADD COLUMN document_date TEXT"),
            (
                "hidden_duplicate",
                "ALTER TABLE files ADD COLUMN hidden_duplicate INTEGER NOT NULL DEFAULT 0",
            ),
            ("parent_id", "ALTER TABLE files ADD COLUMN parent_id INTEGER"),
            ("part_index", "ALTER TABLE files ADD COLUMN part_index INTEGER"),
            (
                "processing_failures",
                "ALTER TABLE files ADD COLUMN processing_failures INTEGER NOT NULL DEFAULT 0",
            ),
            (
                "processing_permanent",
                "ALTER TABLE files ADD COLUMN processing_permanent INTEGER NOT NULL DEFAULT 0",
            ),
        ):
            if col not in cols:
                conn.execute(ddl)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_hidden_dup ON files(hidden_duplicate)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_files_parent ON files(parent_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_parent_part ON files(parent_id, part_index)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_status_rag "
            "ON files(deleted, parent_id, processing_status, rag_status)"
        )

    def _migrate_to_v3(self, conn: sqlite3.Connection) -> None:
        """Add parent/part segment columns for one-file many-segments indexing."""
        self._ensure_file_columns(conn)

    def _migrate_to_v4(self, conn: sqlite3.Connection) -> None:
        """Anonymous person/object gallery for vision cross-image matching."""
        self._ensure_visual_entities(conn)

    def _migrate_to_v5(self, conn: sqlite3.Connection) -> None:
        """Track indexer/vision self-writes so FS echo events are ignored."""
        self._ensure_self_writes(conn)

    def _migrate_to_v6(self, conn: sqlite3.Connection) -> None:
        """FTS without path: index filename + path-stripped fact_card_fts only."""
        self._ensure_file_columns(conn)
        # Drop old FTS first — UPDATEs during backfill would fire stale triggers.
        conn.executescript(
            """
            DROP TRIGGER IF EXISTS files_ai;
            DROP TRIGGER IF EXISTS files_ad;
            DROP TRIGGER IF EXISTS files_au;
            DROP TABLE IF EXISTS files_fts;
            """
        )
        self._backfill_fact_card_fts(conn)
        self._rebuild_yaml_fts(conn)

    def _migrate_to_v7(self, conn: sqlite3.Connection) -> None:
        """Drop identity filename from fact_card_fts; search subjects/keywords only."""
        self._ensure_file_columns(conn)
        conn.executescript(
            """
            DROP TRIGGER IF EXISTS files_ai;
            DROP TRIGGER IF EXISTS files_ad;
            DROP TRIGGER IF EXISTS files_au;
            DROP TABLE IF EXISTS files_fts;
            """
        )
        self._backfill_fact_card_fts(conn)
        self._rebuild_yaml_fts(conn)

    def _migrate_to_v8(self, conn: sqlite3.Connection) -> None:
        """Add monotonic sync_seq tracking for fleet SQLite delta replication."""
        self._ensure_file_columns(conn)
        self._ensure_sync_tracking(conn)

    def _ensure_sync_tracking(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sync_counter (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                seq INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO sync_counter(id, seq) VALUES (1, 0);

            CREATE TABLE IF NOT EXISTS file_sync_seq (
                file_id INTEGER PRIMARY KEY,
                sync_seq INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_file_sync_seq ON file_sync_seq(sync_seq, file_id);
            """
        )
        is_rep_row = conn.execute(
            "SELECT value FROM meta WHERE key = 'is_replica'"
        ).fetchone()
        if is_rep_row and str(is_rep_row["value"]) == "1":
            # Replica DBs preserve authoritative sync_seq from the owning host.
            conn.executescript(
                """
                DROP TRIGGER IF EXISTS files_sync_ai;
                DROP TRIGGER IF EXISTS files_sync_au;
                """
            )
            return
        conn.executescript(
            """
            DROP TRIGGER IF EXISTS files_sync_ai;
            DROP TRIGGER IF EXISTS files_sync_au;

            CREATE TRIGGER files_sync_ai AFTER INSERT ON files
            BEGIN
                UPDATE sync_counter SET seq = seq + 1 WHERE id = 1;
                INSERT INTO file_sync_seq(file_id, sync_seq)
                VALUES (new.id, (SELECT seq FROM sync_counter WHERE id = 1))
                ON CONFLICT(file_id) DO UPDATE SET sync_seq = excluded.sync_seq;
            END;

            CREATE TRIGGER files_sync_au AFTER UPDATE ON files
            BEGIN
                UPDATE sync_counter SET seq = seq + 1 WHERE id = 1;
                INSERT INTO file_sync_seq(file_id, sync_seq)
                VALUES (new.id, (SELECT seq FROM sync_counter WHERE id = 1))
                ON CONFLICT(file_id) DO UPDATE SET sync_seq = excluded.sync_seq;
            END;
            """
        )

    def mark_as_replica(self, source_node_id: str) -> None:
        """Configure this DB as a read replica for ``source_node_id``."""
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('is_replica', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = '1'"
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('replica_source_node_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(source_node_id),),
            )
            self._ensure_sync_tracking(conn)

    def current_sync_cursor(self) -> tuple[int, int]:
        """Return ``(max_sync_seq, max_id_at_max_seq)`` for this DB."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(sync_seq), 0) AS mseq FROM file_sync_seq"
            ).fetchone()
            mseq = int(row["mseq"] or 0) if row else 0
            if mseq > 0:
                row2 = conn.execute(
                    "SELECT COALESCE(MAX(file_id), 0) AS mid FROM file_sync_seq WHERE sync_seq = ?",
                    (mseq,),
                ).fetchone()
            else:
                row2 = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS mid FROM files"
                ).fetchone()
            mid = int(row2["mid"] or 0) if row2 else 0
            return mseq, mid

    _SYNC_FILE_COLUMNS = (
        "id",
        "path",
        "root",
        "filename",
        "extension",
        "mime_type",
        "size",
        "created_time",
        "modified_time",
        "sha256",
        "content_type",
        "extracted_text",
        "summary",
        "tags",
        "image_description",
        "fact_card",
        "fact_card_fts",
        "document_date",
        "hidden_duplicate",
        "parent_id",
        "part_index",
        "processing_status",
        "processing_error",
        "processing_failures",
        "processing_permanent",
        "indexed_at",
        "rag_status",
        "qdrant_document_id",
        "summary_prompt_version",
        "vision_prompt_version",
        "record_version",
        "deleted",
        "updated_at",
    )

    def export_delta_rows(
        self, since_seq: int = 0, after_id: int = 0, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Export rows strictly after ``(since_seq, after_id)`` ordered by ``(sync_seq, id)``."""
        cols_sql = ", ".join(f"f.{c}" for c in self._SYNC_FILE_COLUMNS)
        lim = max(1, min(int(limit), 2000))
        with self.connect() as conn:
            if int(since_seq) == 0:
                rows = conn.execute(
                    f"SELECT {cols_sql}, COALESCE(s.sync_seq, 0) AS sync_seq "
                    f"FROM files f LEFT JOIN file_sync_seq s ON s.file_id = f.id "
                    f"WHERE (COALESCE(s.sync_seq, 0) > 0) "
                    f"   OR (COALESCE(s.sync_seq, 0) = 0 AND f.id > ?) "
                    f"ORDER BY COALESCE(s.sync_seq, 0) ASC, f.id ASC LIMIT ?",
                    (int(after_id), lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {cols_sql}, s.sync_seq AS sync_seq "
                    f"FROM file_sync_seq s JOIN files f ON f.id = s.file_id "
                    f"WHERE (s.sync_seq > ?) OR (s.sync_seq = ? AND f.id > ?) "
                    f"ORDER BY s.sync_seq ASC, f.id ASC LIMIT ?",
                    (int(since_seq), int(since_seq), int(after_id), lim),
                ).fetchall()
            return [dict(r) for r in rows]

    def apply_replica_rows(self, rows: list[dict[str, Any]]) -> int:
        """Upsert replicated file rows into a replica DB (preserving sync_seq & FTS5)."""
        if not rows:
            return 0
        cols = [c for c in self._SYNC_FILE_COLUMNS if c != "id"]
        placeholders = ", ".join("?" for _ in cols)
        col_list = ", ".join(cols)
        update_set = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "path")
        sql = (
            f"INSERT INTO files ({col_list}) VALUES ({placeholders}) "
            f"ON CONFLICT(path) DO UPDATE SET {update_set}"
        )
        applied = 0
        with self.connect() as conn:
            for row in rows:
                if not isinstance(row, dict) or not row.get("path"):
                    continue
                vals = [row.get(c) for c in cols]
                conn.execute(sql, vals)
                fid_row = conn.execute(
                    "SELECT id FROM files WHERE path = ?", (row["path"],)
                ).fetchone()
                if fid_row:
                    seq_val = int(row.get("sync_seq") or 0)
                    conn.execute(
                        "INSERT INTO file_sync_seq(file_id, sync_seq) VALUES (?, ?) "
                        "ON CONFLICT(file_id) DO UPDATE SET sync_seq = excluded.sync_seq",
                        (int(fid_row["id"]), seq_val),
                    )
                applied += 1
        return applied

    def _backfill_fact_card_fts(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT id, fact_card FROM files WHERE fact_card IS NOT NULL AND fact_card != ''"
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE files SET fact_card_fts = ? WHERE id = ?",
                (_sanitize_fact_card_for_fts(row["fact_card"]), row["id"]),
            )

    def _ensure_self_writes(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS self_writes (
                path TEXT PRIMARY KEY,
                stamped_at TEXT NOT NULL,
                mtime_ns INTEGER,
                expires_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_self_writes_expires ON self_writes(expires_at);
            """
        )

    def _ensure_visual_entities(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS visual_entities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                entity_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                label TEXT,
                bbox TEXT,
                embedding TEXT NOT NULL,
                quality REAL NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(file_id) REFERENCES files(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_visual_entities_file ON visual_entities(file_id);
            CREATE INDEX IF NOT EXISTS idx_visual_entities_entity ON visual_entities(entity_id);
            CREATE INDEX IF NOT EXISTS idx_visual_entities_kind ON visual_entities(kind);
            """
        )

    def _ensure_visual_entity_names(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS visual_entity_names (
                entity_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        self._ensure_visual_entity_aliases(conn)
        self._ensure_visual_entity_rejects(conn)

    def _migrate_to_v9(self, conn: sqlite3.Connection) -> None:
        """User-assigned names for person and object clusters."""
        self._ensure_visual_entity_names(conn)

    def _ensure_visual_entity_aliases(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS visual_entity_aliases (
                entity_id TEXT PRIMARY KEY,
                canonical_id TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_visual_entity_aliases_canonical
                ON visual_entity_aliases(canonical_id);
            """
        )

    def _migrate_to_v10(self, conn: sqlite3.Connection) -> None:
        """Merged person/object IDs keep pointing at the surviving cluster."""
        self._ensure_visual_entity_aliases(conn)

    def _ensure_visual_entity_rejects(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS visual_entity_rejects (
                file_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                bbox TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                new_entity_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (file_id, kind, bbox, entity_id)
            );
            CREATE INDEX IF NOT EXISTS idx_visual_entity_rejects_file
                ON visual_entity_rejects(file_id);
            """
        )

    def _migrate_to_v11(self, conn: sqlite3.Connection) -> None:
        """Photos marked as mismatches stay off the rejected cluster."""
        self._ensure_visual_entity_rejects(conn)

    def _table_columns(self, conn: sqlite3.Connection, table: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r["name"] for r in rows}

    def _migrate_to_v2(self, conn: sqlite3.Connection) -> None:
        self._ensure_file_columns(conn)
        # Rebuild FTS before seeding cards so UPDATE triggers use the new shape.
        self._rebuild_yaml_fts(conn)
        # Seed fact cards from existing summary/tags so FTS is not empty after cutover.
        conn.execute(
            """
            UPDATE files
            SET fact_card = TRIM(
              'filename: ' || COALESCE(filename, '') || char(10) ||
              'path: ' || COALESCE(path, '') || char(10) ||
              'modified_time: ' || COALESCE(modified_time, '') || char(10) ||
              CASE
                WHEN summary IS NOT NULL AND summary != ''
                THEN 'summary: ' || summary || char(10)
                ELSE ''
              END ||
              CASE
                WHEN tags IS NOT NULL AND tags != ''
                THEN 'keywords: ' || tags || char(10)
                ELSE ''
              END ||
              CASE
                WHEN image_description IS NOT NULL AND image_description != ''
                THEN 'image: ' || image_description || char(10)
                ELSE ''
              END
            )
            WHERE (fact_card IS NULL OR fact_card = '')
              AND deleted = 0
            """
        )
        self._refresh_all_duplicate_flags(conn)

    def _fts_columns(self, conn: sqlite3.Connection) -> list[str]:
        try:
            rows = conn.execute("PRAGMA table_info(files_fts)").fetchall()
        except sqlite3.OperationalError:
            return []
        return [r["name"] for r in rows]

    def _ensure_yaml_fts(self, conn: sqlite3.Connection) -> None:
        # Filename + path-stripped fact_card_fts — never index raw paths.
        cols = set(self._fts_columns(conn))
        if cols == {"filename", "fact_card_fts"}:
            return
        self._ensure_file_columns(conn)
        conn.executescript(
            """
            DROP TRIGGER IF EXISTS files_ai;
            DROP TRIGGER IF EXISTS files_ad;
            DROP TRIGGER IF EXISTS files_au;
            DROP TABLE IF EXISTS files_fts;
            """
        )
        self._backfill_fact_card_fts(conn)
        self._rebuild_yaml_fts(conn)

    def _rebuild_yaml_fts(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            DROP TRIGGER IF EXISTS files_ai;
            DROP TRIGGER IF EXISTS files_ad;
            DROP TRIGGER IF EXISTS files_au;
            DROP TABLE IF EXISTS files_fts;

            CREATE VIRTUAL TABLE files_fts USING fts5(
                filename,
                fact_card_fts,
                content='files',
                content_rowid='id'
            );

            CREATE TRIGGER IF NOT EXISTS files_ai AFTER INSERT ON files BEGIN
              INSERT INTO files_fts(rowid, filename, fact_card_fts)
              VALUES (
                new.id,
                new.filename,
                coalesce(new.fact_card_fts, '')
              );
            END;

            CREATE TRIGGER IF NOT EXISTS files_ad AFTER DELETE ON files BEGIN
              INSERT INTO files_fts(files_fts, rowid, filename, fact_card_fts)
              VALUES (
                'delete',
                old.id,
                old.filename,
                coalesce(old.fact_card_fts, '')
              );
            END;

            CREATE TRIGGER IF NOT EXISTS files_au AFTER UPDATE ON files BEGIN
              INSERT INTO files_fts(files_fts, rowid, filename, fact_card_fts)
              VALUES (
                'delete',
                old.id,
                old.filename,
                coalesce(old.fact_card_fts, '')
              );
              INSERT INTO files_fts(rowid, filename, fact_card_fts)
              VALUES (
                new.id,
                new.filename,
                coalesce(new.fact_card_fts, '')
              );
            END;
            """
        )
        # Always repopulate from the content table. External-content FTS5 can be
        # left unsearchable after a partial migrate; 'rebuild' is the reliable fix.
        try:
            conn.execute("INSERT INTO files_fts(files_fts) VALUES('rebuild')")
        except sqlite3.OperationalError:
            conn.execute(
                """
                INSERT INTO files_fts(rowid, filename, fact_card_fts)
                SELECT id, filename, coalesce(fact_card_fts, '')
                FROM files
                """
            )

    def _refresh_all_duplicate_flags(self, conn: sqlite3.Connection) -> None:
        conn.execute("UPDATE files SET hidden_duplicate = 0 WHERE deleted = 0")
        rows = conn.execute(
            """
            SELECT sha256
            FROM files
            WHERE deleted = 0
              AND parent_id IS NULL
              AND sha256 IS NOT NULL AND sha256 != ''
            GROUP BY sha256
            HAVING COUNT(*) > 1
            """,
        ).fetchall()
        for row in rows:
            self._refresh_duplicate_flags_conn(conn, row["sha256"])

    def _refresh_duplicate_flags_conn(self, conn: sqlite3.Connection, digest: str) -> None:
        if not digest:
            return
        rows = conn.execute(
            """
            SELECT id, path, modified_time, document_date
            FROM files
            WHERE deleted = 0 AND parent_id IS NULL AND sha256 = ?
            ORDER BY
              COALESCE(document_date, '') DESC,
              modified_time DESC,
              length(path) ASC,
              id ASC
            """,
            (digest,),
        ).fetchall()
        if len(rows) <= 1:
            if rows:
                conn.execute(
                    "UPDATE files SET hidden_duplicate = 0 WHERE id = ?",
                    (rows[0]["id"],),
                )
            return
        canonical_id = rows[0]["id"]
        conn.execute(
            "UPDATE files SET hidden_duplicate = 0 WHERE id = ?",
            (canonical_id,),
        )
        other_ids = [r["id"] for r in rows[1:]]
        placeholders = ",".join("?" for _ in other_ids)
        conn.execute(
            f"UPDATE files SET hidden_duplicate = 1 WHERE id IN ({placeholders})",
            other_ids,
        )

    def refresh_duplicate_flags(self, digest: str) -> None:
        with self.connect() as conn:
            self._refresh_duplicate_flags_conn(conn, digest)

    def record_embedding_sidecar(
        self,
        sha256: str,
        sidecar_path: str,
        source_path: str,
        *,
        model: str = "",
        vector_size: int = 0,
        chunk_count: int = 0,
    ) -> None:
        digest = (sha256 or "").strip().lower()
        if not digest or not sidecar_path:
            return
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO embedding_sidecars
                    (sha256, sidecar_path, source_path, model, vector_size, chunk_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    sidecar_path = excluded.sidecar_path,
                    source_path = excluded.source_path,
                    model = excluded.model,
                    vector_size = excluded.vector_size,
                    chunk_count = excluded.chunk_count,
                    updated_at = excluded.updated_at
                """,
                (
                    digest,
                    sidecar_path,
                    source_path,
                    model or "",
                    int(vector_size or 0),
                    int(chunk_count or 0),
                    utc_now(),
                ),
            )

    def get_embedding_sidecar(self, sha256: str) -> dict[str, Any] | None:
        digest = (sha256 or "").strip().lower()
        if not digest:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM embedding_sidecars WHERE sha256 = ?",
                (digest,),
            ).fetchone()
            return dict(row) if row else None

    def list_paths_by_sha256(
        self,
        digest: str,
        *,
        exclude_path: str | None = None,
    ) -> list[str]:
        digest = (digest or "").strip()
        if not digest:
            return []
        with self.connect() as conn:
            if exclude_path:
                rows = conn.execute(
                    "SELECT path FROM files WHERE deleted = 0 AND sha256 = ? AND path != ? ORDER BY id ASC LIMIT 20",
                    (digest, exclude_path),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT path FROM files WHERE deleted = 0 AND sha256 = ? ORDER BY id ASC LIMIT 20",
                    (digest,),
                ).fetchall()
            return [str(r["path"]) for r in rows if r["path"]]

    def find_text_donor_by_sha256(
        self,
        digest: str,
        *,
        exclude_id: int | None = None,
    ) -> FileRecord | None:
        """Return another file (any user) with the same hash that already has text metadata."""
        digest = (digest or "").strip()
        if not digest:
            return None
        with self.connect() as conn:
            params: list[Any] = [digest]
            exclude_sql = ""
            if exclude_id is not None:
                exclude_sql = " AND id != ?"
                params.append(int(exclude_id))
            row = conn.execute(
                f"""
                SELECT * FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND sha256 = ?
                  AND processing_status IN ('indexed', 'unchanged')
                  AND summary IS NOT NULL
                  AND summary != ''
                  {exclude_sql}
                ORDER BY
                  COALESCE(hidden_duplicate, 0) ASC,
                  updated_at DESC,
                  id ASC
                LIMIT 1
                """,
                params,
            ).fetchone()
            return self._row_to_file(row) if row else None  # type: ignore[arg-type]

    def find_rag_donor_by_sha256(
        self,
        digest: str,
        *,
        exclude_id: int | None = None,
    ) -> FileRecord | None:
        """Return another file with the same hash that already has RAG vectors."""
        digest = (digest or "").strip()
        if not digest:
            return None
        with self.connect() as conn:
            params: list[Any] = [digest]
            exclude_sql = ""
            if exclude_id is not None:
                exclude_sql = " AND id != ?"
                params.append(int(exclude_id))
            row = conn.execute(
                f"""
                SELECT * FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND sha256 = ?
                  AND rag_status = 'indexed'
                  AND qdrant_document_id IS NOT NULL
                  AND qdrant_document_id != ''
                  {exclude_sql}
                ORDER BY
                  COALESCE(hidden_duplicate, 0) ASC,
                  updated_at DESC,
                  id ASC
                LIMIT 1
                """,
                params,
            ).fetchone()
            return self._row_to_file(row) if row else None  # type: ignore[arg-type]

    def list_active_by_sha256(self, digest: str) -> list[FileRecord]:
        """Return all active non-segment files with this sha256, canonical first."""
        digest = (digest or "").strip()
        if not digest:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND sha256 = ?
                ORDER BY
                  COALESCE(hidden_duplicate, 0) ASC,
                  modified_time DESC,
                  id ASC
                """,
                (digest,),
            ).fetchall()
            return [self._row_to_file(r) for r in rows]  # type: ignore[arg-type]

    def unreferenced_qdrant_document_ids(
        self,
        doc_ids: list[str],
        *,
        exclude_ids: set[int] | None = None,
    ) -> list[str]:
        """Return the subset of ``doc_ids`` no longer held by any surviving active file."""
        unique = [d for d in dict.fromkeys(str(x).strip() for x in doc_ids if x)]
        if not unique:
            return []
        excl = {int(i) for i in (exclude_ids or set())}
        still_used: set[str] = set()
        with self.connect() as conn:
            chunk = 400
            for off in range(0, len(unique), chunk):
                part = unique[off : off + chunk]
                ph = ",".join("?" for _ in part)
                rows = conn.execute(
                    f"""
                    SELECT id, qdrant_document_id FROM files
                    WHERE deleted = 0
                      AND rag_status != 'pending_delete'
                      AND qdrant_document_id IN ({ph})
                    """,
                    part,
                ).fetchall()
                for row in rows:
                    if int(row["id"]) not in excl:
                        still_used.add(str(row["qdrant_document_id"]))
        return [d for d in unique if d not in still_used]

    def find_vision_donor_by_sha256(
        self,
        digest: str,
        *,
        exclude_id: int | None = None,
    ) -> FileRecord | None:
        """Return another image with the same hash that already has vision output."""
        digest = (digest or "").strip()
        if not digest:
            return None
        with self.connect() as conn:
            params: list[Any] = [digest]
            exclude_sql = ""
            if exclude_id is not None:
                exclude_sql = " AND id != ?"
                params.append(int(exclude_id))
            rows = conn.execute(
                f"""
                SELECT * FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND content_type = 'image'
                  AND sha256 = ?
                  AND processing_status = 'indexed'
                  AND (
                    (image_description IS NOT NULL AND image_description != '')
                    OR (fact_card IS NOT NULL AND fact_card != '')
                  )
                  {exclude_sql}
                ORDER BY
                  COALESCE(hidden_duplicate, 0) ASC,
                  updated_at DESC,
                  id ASC
                LIMIT 20
                """,
                params,
            ).fetchall()
            from marvinos_common.vision_text import is_real_vision_description

            for row in rows:
                donor = self._row_to_file(row)
                if donor and is_real_vision_description(donor.image_description):
                    return donor
            return None

    @staticmethod
    def _vision_incomplete_sql(*, alias: str = "s") -> str:
        """SQL fragment: same-hash sibling still needs vision meta / is queued."""
        a = alias
        return f"""
          (
            {a}.processing_status IN ('pending_vision', 'processing_vision')
            OR (
              ({a}.image_description IS NULL OR {a}.image_description = '')
              AND ({a}.fact_card IS NULL OR {a}.fact_card = '')
            )
          )
        """

    def list_vision_incomplete_by_sha256(
        self,
        digest: str,
        *,
        exclude_id: int | None = None,
        limit: int = 5000,
    ) -> list[FileRecord]:
        """Images with this hash that are queued or missing vision metadata."""
        digest = (digest or "").strip()
        if not digest:
            return []
        with self.connect() as conn:
            params: list[Any] = [digest]
            exclude_sql = ""
            if exclude_id is not None:
                exclude_sql = " AND id != ?"
                params.append(int(exclude_id))
            params.append(max(1, int(limit)))
            rows = conn.execute(
                f"""
                SELECT * FROM files s
                WHERE s.deleted = 0
                  AND s.parent_id IS NULL
                  AND s.content_type = 'image'
                  AND s.sha256 = ?
                  {exclude_sql}
                  AND {self._vision_incomplete_sql(alias="s")}
                ORDER BY s.id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_file(r) for r in rows if r]  # type: ignore[misc]

    def list_sha256_needing_vision_backfill(self, *, limit: int = 5000) -> list[str]:
        """Digests that have a vision-complete donor and at least one incomplete twin.

        Uses a single GROUP BY over ``sha256`` (index-friendly) instead of a
        correlated EXISTS, which locks the DB for minutes on large catalogs.
        """
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT sha256
                FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND content_type = 'image'
                  AND sha256 IS NOT NULL AND sha256 != ''
                GROUP BY sha256
                HAVING COUNT(*) > 1
                   AND SUM(
                     CASE
                       WHEN processing_status = 'indexed'
                        AND (
                          (image_description IS NOT NULL AND image_description != '')
                          OR (fact_card IS NOT NULL AND fact_card != '')
                        )
                       THEN 1 ELSE 0
                     END
                   ) > 0
                   AND SUM(
                     CASE
                       WHEN processing_status IN ('pending_vision', 'processing_vision')
                         OR (
                           (image_description IS NULL OR image_description = '')
                           AND (fact_card IS NULL OR fact_card = '')
                         )
                       THEN 1 ELSE 0
                     END
                   ) > 0
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [str(r["sha256"]) for r in rows if r and r["sha256"]]

    def propagate_vision_to_sha256_siblings(
        self,
        donor_id: int,
        digest: str,
        *,
        note: str | None = None,
        limit: int = 5000,
    ) -> int:
        """Copy vision meta/entities from donor to incomplete same-hash siblings.

        Marks siblings ``indexed`` and clears them from the vision queue.
        Uses one bulk UPDATE (plus optional entity clone) so startup backfill
        does not open a write transaction per twin.
        Returns number of files updated.
        """
        digest = (digest or "").strip()
        donor = self.get_by_id(int(donor_id))
        if not donor or not digest:
            return 0
        from marvinos_common.vision_text import is_real_vision_description

        if not is_real_vision_description(donor.image_description):
            return 0
        entities = self.list_visual_entities_for_file(int(donor_id))
        copied_entities = [
            {
                "entity_id": e.get("entity_id"),
                "kind": e.get("kind"),
                "label": e.get("label"),
                "bbox": e.get("bbox"),
                "embedding": e.get("embedding") or [],
                "quality": e.get("quality") or 0.0,
            }
            for e in entities
            if e.get("entity_id") and e.get("kind")
        ]
        now = utc_now()
        msg = (note or f"vision reused sha256 from {donor.path}")[:2000]
        fact_card_fts = _sanitize_fact_card_for_fts(donor.fact_card)
        donor_summary = (donor.summary or "").strip()
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id FROM files s
                WHERE s.deleted = 0
                  AND s.parent_id IS NULL
                  AND s.content_type = 'image'
                  AND s.sha256 = ?
                  AND s.id != ?
                  AND {self._vision_incomplete_sql(alias="s")}
                ORDER BY s.id ASC
                LIMIT ?
                """,
                (digest, int(donor_id), max(1, int(limit))),
            ).fetchall()
            ids = [int(r["id"]) for r in rows if r and r["id"] is not None]
            if not ids:
                return 0
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"""
                UPDATE files SET
                  image_description = ?,
                  fact_card = ?,
                  fact_card_fts = ?,
                  tags = ?,
                  summary = CASE
                    WHEN (summary IS NULL OR summary = '') AND ? != ''
                    THEN ?
                    ELSE summary
                  END,
                  vision_prompt_version = ?,
                  sha256 = ?,
                  processing_status = 'indexed',
                  processing_error = ?,
                  indexed_at = ?,
                  updated_at = ?
                WHERE id IN ({placeholders})
                """,
                [
                    donor.image_description,
                    donor.fact_card,
                    fact_card_fts,
                    donor.tags,
                    donor_summary,
                    donor.summary,
                    donor.vision_prompt_version,
                    digest,
                    msg,
                    now,
                    now,
                    *ids,
                ],
            )
            if copied_entities:
                for file_id in ids:
                    conn.execute(
                        "DELETE FROM visual_entities WHERE file_id = ?",
                        (file_id,),
                    )
                    for ent in copied_entities:
                        conn.execute(
                            """
                            INSERT INTO visual_entities(
                                file_id, entity_id, kind, label, bbox,
                                embedding, quality, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                file_id,
                                str(ent["entity_id"]),
                                str(ent["kind"]),
                                ent.get("label"),
                                (
                                    json.dumps(ent.get("bbox"))
                                    if ent.get("bbox") is not None
                                    else None
                                ),
                                encode_embedding(ent.get("embedding") or []),
                                float(ent.get("quality") or 0.0),
                                now,
                            ),
                        )
        self.refresh_duplicate_flags(digest)
        return len(ids)

    def backfill_vision_from_hash_duplicates(
        self, *, limit_digests: int = 5000
    ) -> dict[str, int]:
        """On startup: fill incomplete twins from any already-complete hash donor."""
        digests = self.list_sha256_needing_vision_backfill(limit=limit_digests)
        files = 0
        used = 0
        for digest in digests:
            donor = self.find_vision_donor_by_sha256(digest)
            if not donor or not donor.id:
                continue
            used += 1
            files += self.propagate_vision_to_sha256_siblings(
                int(donor.id),
                digest,
                note=f"vision backfill sha256 from {donor.path}",
            )
        return {"digests": used, "files": files}

    def list_rag_incomplete_by_sha256(
        self,
        digest: str,
        *,
        exclude_id: int | None = None,
        limit: int = 5000,
    ) -> list[FileRecord]:
        """Same-hash siblings still pending/stale/error for RAG."""
        digest = (digest or "").strip()
        if not digest:
            return []
        with self.connect() as conn:
            params: list[Any] = [digest]
            exclude_sql = ""
            if exclude_id is not None:
                exclude_sql = " AND id != ?"
                params.append(int(exclude_id))
            params.append(max(1, int(limit)))
            rows = conn.execute(
                f"""
                SELECT * FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND sha256 = ?
                  AND rag_status IN ('pending', 'stale', 'error', 'indexing')
                  AND extracted_text IS NOT NULL AND extracted_text != ''
                  {exclude_sql}
                ORDER BY id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_file(r) for r in rows if r]  # type: ignore[misc]

    def list_sha256_needing_rag_backfill(self, *, limit: int = 2000) -> list[str]:
        """Digests with a RAG-complete donor and at least one incomplete twin."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT sha256
                FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND sha256 IS NOT NULL AND sha256 != ''
                GROUP BY sha256
                HAVING COUNT(*) > 1
                   AND SUM(
                     CASE
                       WHEN rag_status = 'indexed'
                        AND qdrant_document_id IS NOT NULL
                        AND qdrant_document_id != ''
                       THEN 1 ELSE 0
                     END
                   ) > 0
                   AND SUM(
                     CASE
                       WHEN rag_status IN ('pending', 'stale', 'error', 'indexing')
                        AND extracted_text IS NOT NULL
                        AND extracted_text != ''
                       THEN 1 ELSE 0
                     END
                   ) > 0
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
            return [str(r["sha256"]) for r in rows if r and r["sha256"]]

    def list_duplicate_groups(self, limit: int = 200) -> list[dict[str, Any]]:
        with self.connect() as conn:
            digests = conn.execute(
                """
                SELECT sha256, COUNT(*) AS c
                FROM files
                WHERE deleted = 0 AND parent_id IS NULL AND sha256 IS NOT NULL AND sha256 != ''
                GROUP BY sha256
                HAVING COUNT(*) > 1
                ORDER BY c DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            groups: list[dict[str, Any]] = []
            for dig in digests:
                members = conn.execute(
                    """
                    SELECT id, path, filename, modified_time, document_date,
                           hidden_duplicate, size
                    FROM files
                    WHERE deleted = 0 AND parent_id IS NULL AND sha256 = ?
                    ORDER BY hidden_duplicate ASC, modified_time DESC, id ASC
                    """,
                    (dig["sha256"],),
                ).fetchall()
                groups.append(
                    {
                        "sha256": dig["sha256"],
                        "count": int(dig["c"]),
                        "files": [dict(m) for m in members],
                    }
                )
            return groups

    def _row_to_file(self, row: sqlite3.Row | None) -> FileRecord | None:
        if row is None:
            return None
        data = dict(row)
        return FileRecord(**{k: data[k] for k in FileRecord.__dataclass_fields__ if k in data})

    def upsert_file(self, record: FileRecord) -> int:
        record.updated_at = utc_now()
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM files WHERE path = ?", (record.path,)
            ).fetchone()
            fields = [
                "path",
                "root",
                "filename",
                "extension",
                "mime_type",
                "size",
                "created_time",
                "modified_time",
                "sha256",
                "content_type",
                "extracted_text",
                "summary",
                "tags",
                "image_description",
                "fact_card",
                "fact_card_fts",
                "document_date",
                "hidden_duplicate",
                "parent_id",
                "part_index",
                "processing_status",
                "processing_error",
                "indexed_at",
                "rag_status",
                "qdrant_document_id",
                "summary_prompt_version",
                "vision_prompt_version",
                "record_version",
                "deleted",
                "updated_at",
            ]
            fact_card_fts = _sanitize_fact_card_for_fts(record.fact_card)
            values = [
                fact_card_fts if f == "fact_card_fts" else getattr(record, f)
                for f in fields
            ]
            if existing:
                sets = ", ".join(f"{f} = ?" for f in fields if f != "path")
                conn.execute(
                    f"UPDATE files SET {sets} WHERE path = ?",
                    [
                        (
                            fact_card_fts
                            if f == "fact_card_fts"
                            else getattr(record, f)
                        )
                        for f in fields
                        if f != "path"
                    ]
                    + [record.path],
                )
                file_id = int(existing["id"])
            else:
                placeholders = ", ".join("?" for _ in fields)
                cur = conn.execute(
                    f"INSERT INTO files ({', '.join(fields)}) VALUES ({placeholders})",
                    values,
                )
                file_id = int(cur.lastrowid)
            if record.sha256 and record.deleted == 0 and record.parent_id is None:
                self._refresh_duplicate_flags_conn(conn, record.sha256)
            # Track processing failures so scans stop retrying files that can never
            # succeed (or have failed PROCESSING_FAILURE_LIMIT times).
            if record.processing_status == "error":
                perm = 1 if is_permanent_processing_error(record.processing_error) else 0
                conn.execute(
                    """
                    UPDATE files
                    SET processing_failures = processing_failures + 1,
                        processing_permanent = CASE
                            WHEN ? = 1 OR processing_failures + 1 >= ? THEN 1
                            ELSE processing_permanent
                        END
                    WHERE path = ?
                    """,
                    (perm, PROCESSING_FAILURE_LIMIT, record.path),
                )
            else:
                conn.execute(
                    """
                    UPDATE files
                    SET processing_failures = 0, processing_permanent = 0
                    WHERE path = ? AND (processing_failures != 0 OR processing_permanent != 0)
                    """,
                    (record.path,),
                )
            return file_id

    def get_by_path(self, path: str, include_deleted: bool = False) -> FileRecord | None:
        with self.connect() as conn:
            if include_deleted:
                row = conn.execute("SELECT * FROM files WHERE path = ?", (path,)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM files WHERE path = ? AND deleted = 0", (path,)
                ).fetchone()
            return self._row_to_file(row)

    def get_by_id(self, file_id: int, include_deleted: bool = False) -> FileRecord | None:
        with self.connect() as conn:
            if include_deleted:
                row = conn.execute(
                    "SELECT * FROM files WHERE id = ?", (file_id,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM files WHERE id = ? AND deleted = 0", (file_id,)
                ).fetchone()
            return self._row_to_file(row)

    def mark_deleted(self, path: str) -> None:
        with self.connect() as conn:
            row = conn.execute("SELECT id FROM files WHERE path = ?", (path,)).fetchone()
            conn.execute(
                """
                UPDATE files
                SET deleted = 1,
                    processing_status = 'deleted',
                    rag_status = 'pending_delete',
                    updated_at = ?
                WHERE path = ?
                """,
                (utc_now(), path),
            )
            if row:
                conn.execute(
                    """
                    UPDATE files
                    SET deleted = 1,
                        processing_status = 'deleted',
                        rag_status = 'skipped',
                        updated_at = ?
                    WHERE parent_id = ?
                    """,
                    (utc_now(), int(row["id"])),
                )

    def mark_deleted_under_prefix(self, prefix: str) -> int:
        """Mark every active file under an excluded directory prefix as deleted.

        Used when prefs add a path exclusion so pending vision/RAG work is
        dequeued without walking the tree file-by-file.
        """
        pref = (prefix or "").rstrip("/")
        if not pref:
            return 0
        now = utc_now()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE files
                SET deleted = 1,
                    processing_status = 'deleted',
                    rag_status = CASE
                      WHEN qdrant_document_id IS NOT NULL AND qdrant_document_id != ''
                      THEN 'pending_delete'
                      ELSE 'skipped'
                    END,
                    updated_at = ?
                WHERE deleted = 0
                  AND (path = ? OR path LIKE ?)
                """,
                (now, pref, f"{pref}/%"),
            )
            return int(cur.rowcount or 0)

    def cancel_jobs_under_prefix(self, prefix: str) -> int:
        """Drop queued work for a folder that left the indexed tree."""
        pref = (prefix or "").rstrip("/")
        if not pref:
            return 0
        with self.connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM jobs
                WHERE status IN ('pending', 'processing')
                  AND (path = ? OR path LIKE ?)
                """,
                (pref, f"{pref}/%"),
            )
            return int(cur.rowcount or 0)

    def list_segments(self, parent_id: int) -> list[FileRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM files
                WHERE parent_id = ? AND deleted = 0
                ORDER BY part_index ASC, id ASC
                """,
                (parent_id,),
            ).fetchall()
            return [self._row_to_file(r) for r in rows if r]  # type: ignore

    def delete_segments_from(self, parent_id: int, from_part_index: int) -> int:
        """Soft-delete segment children at/after from_part_index."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE files
                SET deleted = 1,
                    processing_status = 'deleted',
                    rag_status = 'skipped',
                    updated_at = ?
                WHERE parent_id = ?
                  AND deleted = 0
                  AND COALESCE(part_index, 0) >= ?
                """,
                (utc_now(), parent_id, from_part_index),
            )
            return int(cur.rowcount or 0)

    def mark_deleted_by_content_types(self, allowed_types: set[str]) -> int:
        """Mark active rows whose content_type is outside the allowlist as deleted."""
        if not allowed_types:
            return 0
        placeholders = ",".join("?" for _ in allowed_types)
        with self.connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE files
                SET deleted = 1,
                    processing_status = 'deleted',
                    rag_status = 'pending_delete',
                    updated_at = ?
                WHERE deleted = 0
                  AND content_type NOT IN ({placeholders})
                """,
                [utc_now(), *sorted(allowed_types)],
            )
            return int(cur.rowcount or 0)

    def update_identity(self, old_path: str, new_path: str, root: str, filename: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE files
                SET path = ?, root = ?, filename = ?, extension = ?, updated_at = ?
                WHERE path = ?
                """,
                (
                    new_path,
                    root,
                    filename,
                    Path(filename).suffix.lstrip(".").lower(),
                    utc_now(),
                    old_path,
                ),
            )

    @staticmethod
    def _media_content_types(
        content_types: set[str] | frozenset[str] | None,
    ) -> bool:
        """True when the caller is filtering to image/audio/video (filename OK)."""
        if not content_types:
            return False
        media = {"image", "audio", "video"}
        return bool({str(t).strip().lower() for t in content_types if str(t).strip()} & media)

    def _build_fts_match(
        self,
        tokens: list[str],
        *,
        use_filename: bool,
        joiner: str,
    ) -> str:
        """Build FTS5 MATCH expression.

        Non-media: fact_card_fts only (subjects/keywords/summary — no identity filename).
        Media: filename column (album/photo names) with fact_card_fts as OR fallback.
        """
        if use_filename:
            fname = joiner.join(f'filename : "{t}"' for t in tokens)
            body = joiner.join(f'fact_card_fts : "{t}"' for t in tokens)
            return f"({fname}) OR ({body})"
        return joiner.join(f'fact_card_fts : "{t}"' for t in tokens)

    def search_fts(
        self,
        query: str,
        limit: int = 25,
        offset: int = 0,
        content_types: set[str] | frozenset[str] | None = None,
        *,
        filename_only: bool = True,
        fuzzy_subjects_keywords: bool = True,
        fuzzy_threshold: float = FACT_CARD_FUZZY_THRESHOLD,
        path_prefix: str | None = None,
        path_exact: str | None = None,
    ) -> list[tuple[FileRecord, float]]:
        tokens = _fts_tokens(query)
        if not tokens:
            return []
        # Short keyword queries: AND for precision.
        # Longer / question-like queries: OR for recall (stopwords already dropped).
        joiner = " AND " if len(tokens) <= 3 else " OR "
        use_filename = bool(filename_only and self._media_content_types(content_types))
        # Oversample before fuzzy filter. Short fact cards often BM25-rank above
        # real resumes; pull a wide pool so doc-prefer sort can still fill limit.
        fetch_limit = limit
        if fuzzy_subjects_keywords and not use_filename:
            fetch_limit = min(max(limit * 40, 400), 2000)
        fts_query = self._build_fts_match(tokens, use_filename=use_filename, joiner=joiner)
        type_clause = ""
        type_params: list[Any] = []
        if content_types:
            allowed = sorted({str(t).strip().lower() for t in content_types if str(t).strip()})
            if allowed:
                placeholders = ",".join("?" for _ in allowed)
                type_clause = f" AND files.content_type IN ({placeholders})"
                type_params = allowed
        path_clause, path_params = self._path_scope_sql(
            "files.path", path_prefix=path_prefix, path_exact=path_exact
        )
        with self.connect() as conn:
            try:
                rows = conn.execute(
                    f"""
                    SELECT files.*, bm25(files_fts) AS score
                    FROM files_fts
                    JOIN files ON files.id = files_fts.rowid
                    WHERE files_fts MATCH ? AND files.deleted = 0
                      AND COALESCE(files.hidden_duplicate, 0) = 0
                      AND files.parent_id IS NULL
                      {type_clause}
                      {path_clause}
                    ORDER BY score
                    LIMIT ? OFFSET ?
                    """,
                    (fts_query, *type_params, *path_params, fetch_limit, offset),
                ).fetchall()
            except sqlite3.OperationalError:
                # Fall back to OR if MATCH syntax fails
                fallback_joiner = " OR "
                fts_query = self._build_fts_match(
                    tokens[:8], use_filename=use_filename, joiner=fallback_joiner
                )
                rows = conn.execute(
                    f"""
                    SELECT files.*, bm25(files_fts) AS score
                    FROM files_fts
                    JOIN files ON files.id = files_fts.rowid
                    WHERE files_fts MATCH ? AND files.deleted = 0
                      AND COALESCE(files.hidden_duplicate, 0) = 0
                      AND files.parent_id IS NULL
                      {type_clause}
                      {path_clause}
                    ORDER BY score
                    LIMIT ? OFFSET ?
                    """,
                    (fts_query, *type_params, *path_params, fetch_limit, offset),
                ).fetchall()
            results: list[tuple[FileRecord, float]] = []
            for row in rows:
                data = dict(row)
                score = float(data.pop("score", 0))
                rec = FileRecord(
                    **{k: data[k] for k in FileRecord.__dataclass_fields__ if k in data}
                )
                if (
                    fuzzy_subjects_keywords
                    and not use_filename
                    and not _query_matches_fact_subjects_keywords(
                        tokens, rec.fact_card, threshold=fuzzy_threshold
                    )
                ):
                    continue
                results.append((rec, score))
            if fuzzy_subjects_keywords and not use_filename and results:
                # Prefer substantive docs over tiny configs that share a subject name.
                def _doc_pref(item: tuple[FileRecord, float]) -> tuple:
                    rec, score = item
                    name = (rec.filename or "").lower()
                    ct = (rec.content_type or "").lower()
                    resume = any(t in name for t in ("resume", "cv", "curriculum", "cover"))
                    is_doc = ct in {"document", "text"} or resume
                    return (
                        0 if resume else 1,
                        0 if is_doc else 1,
                        0 if ct == "document" else 1,
                        score,  # bm25: more negative is better
                    )

                results.sort(key=_doc_pref)
            return results[:limit]

    def search_filename_matches(
        self,
        query: str,
        limit: int = 50,
        content_types: set[str] | frozenset[str] | None = None,
        path_prefix: str | None = None,
        path_exact: str | None = None,
    ) -> list[FileRecord]:
        """Find files whose filename contains query tokens (for ranking boost).

        Multi-token queries require ALL tokens in the filename (AND) so
        \"John Vincent\" does not flood results with every John*.mp3.
        """
        tokens = _fts_tokens(query)
        tokens = [t for t in tokens if len(t) >= 3][:6]
        if not tokens:
            return []
        joiner = " AND " if len(tokens) >= 2 else " OR "
        clauses = joiner.join(["lower(filename) LIKE ?" for _ in tokens])
        params: list[Any] = [f"%{t.lower()}%" for t in tokens]
        type_clause = ""
        if content_types:
            allowed = sorted({str(t).strip().lower() for t in content_types if str(t).strip()})
            if allowed:
                placeholders = ",".join("?" for _ in allowed)
                type_clause = f" AND content_type IN ({placeholders})"
                params.extend(allowed)
        path_clause, path_params = self._path_scope_sql(
            "path", path_prefix=path_prefix, path_exact=path_exact
        )
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM files
                WHERE deleted = 0
                  AND COALESCE(hidden_duplicate, 0) = 0
                  AND parent_id IS NULL
                  AND ({clauses})
                  {type_clause}
                  {path_clause}
                ORDER BY modified_time DESC
                LIMIT ?
                """,
                [*params, *path_params, limit],
            ).fetchall()
            return [self._row_to_file(r) for r in rows if r]  # type: ignore

    def _path_scope_sql(
        self,
        column: str,
        *,
        path_prefix: str | None = None,
        path_exact: str | None = None,
    ) -> tuple[str, list[Any]]:
        exact = (path_exact or "").strip()
        if exact:
            return f" AND {column} = ?", [exact]
        prefix = (path_prefix or "").strip().rstrip("/")
        if not prefix:
            return "", []
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return (
            f" AND ({column} = ? OR {column} LIKE ? ESCAPE '\\')",
            [prefix, escaped + "/%"],
        )

    def path_has_indexed_children(self, path: str) -> bool:
        prefix = (path or "").strip().rstrip("/")
        if not prefix:
            return False
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM files
                WHERE deleted = 0 AND path LIKE ? ESCAPE '\\'
                LIMIT 1
                """,
                (escaped + "/%",),
            ).fetchone()
            return row is not None

    def list_file_ids_under_path(self, path: str, *, directory: bool) -> list[int]:
        target = (path or "").strip()
        if not target:
            return []
        with self.connect() as conn:
            if directory:
                prefix = target.rstrip("/")
                escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                rows = conn.execute(
                    """
                    SELECT id FROM files
                    WHERE deleted = 0
                      AND parent_id IS NULL
                      AND (path = ? OR path LIKE ? ESCAPE '\\')
                    """,
                    (prefix, escaped + "/%"),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id FROM files
                    WHERE deleted = 0 AND parent_id IS NULL AND path = ?
                    """,
                    (target,),
                ).fetchall()
            return [int(row["id"]) for row in rows if row and row["id"] is not None]

    def list_pending_rag(self, limit: int = 50) -> list[FileRecord]:
        """Pending/stale immediately; errors only after a short backoff.

        Immediate re-queue of permanent failures (e.g. oversized upserts) caused
        continuous re-embedding of the same huge CSVs.
        """
        error_cutoff = (
            datetime.now(timezone.utc) - timedelta(minutes=10)
        ).replace(microsecond=0).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND content_type IN ('text', 'document')
                  AND extracted_text IS NOT NULL
                  AND extracted_text != ''
                  AND (
                    rag_status IN ('pending', 'stale')
                    OR (rag_status = 'error' AND updated_at < ?)
                  )
                ORDER BY updated_at
                LIMIT ?
                """,
                (error_cutoff, limit),
            ).fetchall()
            return [self._row_to_file(r) for r in rows if r]  # type: ignore

    def claim_next_pending_rag(self) -> FileRecord | None:
        """Atomically claim one pending/stale/error-backoff RAG file for embedding."""
        error_cutoff = (
            datetime.now(timezone.utc) - timedelta(minutes=10)
        ).replace(microsecond=0).isoformat()
        now = utc_now()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND content_type IN ('text', 'document')
                  AND extracted_text IS NOT NULL
                  AND extracted_text != ''
                  AND (
                    rag_status IN ('pending', 'stale')
                    OR (rag_status = 'error' AND updated_at < ?)
                  )
                ORDER BY updated_at
                LIMIT 1
                """,
                (error_cutoff,),
            ).fetchone()
            if not row:
                return None
            cur = conn.execute(
                """
                UPDATE files
                SET rag_status = 'indexing', updated_at = ?
                WHERE id = ?
                  AND (
                    rag_status IN ('pending', 'stale')
                    OR (rag_status = 'error' AND updated_at < ?)
                  )
                """,
                (now, row["id"], error_cutoff),
            )
            if int(cur.rowcount or 0) != 1:
                return None
            data = dict(row)
            data["rag_status"] = "indexing"
            data["updated_at"] = now
            return self._row_to_file(data)  # type: ignore[arg-type]

    def vision_queue_directory_counts(
        self, *, depth: int = 5, limit: int = 25
    ) -> list[dict[str, Any]]:
        """Aggregate pending/processing vision rows by directory prefix."""
        depth = max(1, min(12, int(depth)))
        limit = max(1, min(200, int(limit)))
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT path FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND processing_status IN ('pending_vision', 'processing_vision')
                """
            ).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            path = str(row["path"] or "")
            parts = [p for p in path.strip("/").split("/") if p]
            if not parts:
                continue
            key = "/" + "/".join(parts[:depth])
            counts[key] = counts.get(key, 0) + 1
        ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:limit]
        return [{"path": path, "count": count} for path, count in ranked]

    def list_pending_vision(self, limit: int = 20) -> list[FileRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND content_type = 'image'
                  AND processing_status = 'pending_vision'
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_file(r) for r in rows if r]  # type: ignore

    def claim_pending_vision(self, file_id: int) -> bool:
        """Flip pending_vision -> processing_vision if still pending."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE files
                SET processing_status = 'processing_vision', updated_at = ?
                WHERE id = ? AND processing_status = 'pending_vision' AND deleted = 0
                """,
                (utc_now(), file_id),
            )
            return int(cur.rowcount or 0) > 0

    def requeue_stub_vision(
        self, *, limit: int = 100000, max_bytes: int | None = None
    ) -> int:
        """Return indexed images that only have cheap media metadata to the vision queue."""
        from marvinos_common.vision_text import is_real_vision_description

        remaining = max(1, int(limit))
        updated = 0
        last_id = 0
        note = "vision requeue: indexed row only had media metadata"
        size_limit = int(max_bytes) if max_bytes else 0
        with self.connect() as conn:
            while remaining > 0:
                rows = conn.execute(
                    """
                    SELECT id, image_description, size FROM files
                    WHERE deleted = 0
                      AND parent_id IS NULL
                      AND content_type = 'image'
                      AND processing_status IN ('indexed', 'unchanged', 'error')
                      AND id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (last_id, min(1000, remaining)),
                ).fetchall()
                if not rows:
                    break
                last_id = int(rows[-1]["id"])
                remaining -= len(rows)
                ids = [
                    int(row["id"])
                    for row in rows
                    if row and row["id"] is not None
                    and not is_real_vision_description(row["image_description"])
                    and (
                        size_limit <= 0
                        or row["size"] is None
                        or int(row["size"]) <= size_limit
                    )
                ]
                if not ids:
                    continue
                now = utc_now()
                placeholders = ",".join("?" for _ in ids)
                cur = conn.execute(
                    f"""
                    UPDATE files
                    SET processing_status = 'pending_vision',
                        processing_error = ?,
                        updated_at = ?
                    WHERE id IN ({placeholders})
                    """,
                    [note, now, *ids],
                )
                updated += int(cur.rowcount or 0)
            return updated

    def requeue_vision(self, file_id: int, *, note: str | None = None) -> bool:
        """Return a processing_vision claim to pending so another worker can take it."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE files
                SET processing_status = 'pending_vision',
                    processing_error = ?,
                    updated_at = ?
                WHERE id = ? AND processing_status = 'processing_vision' AND deleted = 0
                """,
                ((note or "")[:2000] or None, utc_now(), file_id),
            )
            return int(cur.rowcount or 0) > 0

    def reclaim_stale_vision(self, *, older_than_seconds: float) -> int:
        """Requeue processing_vision rows stuck longer than the Ollama timeout window."""
        older_than_seconds = max(60.0, float(older_than_seconds))
        # updated_at is ISO-ish text from utc_now(); compare via datetime cutoff string.
        from datetime import datetime, timedelta, timezone

        cutoff = (
            datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
        ).replace(microsecond=0).isoformat()
        note = f"vision requeue: stale processing_vision >{int(older_than_seconds)}s"
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE files
                SET processing_status = 'pending_vision',
                    processing_error = ?,
                    updated_at = ?
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND content_type = 'image'
                  AND processing_status = 'processing_vision'
                  AND updated_at < ?
                """,
                (note[:2000], utc_now(), cutoff),
            )
            return int(cur.rowcount or 0)

    def queue_images_for_vision(
        self,
        *,
        path: str | None = None,
        limit: int = 5000,
    ) -> int:
        """Mark image parents as pending_vision so the vision worker picks them up."""
        now = utc_now()
        with self.connect() as conn:
            if path:
                cur = conn.execute(
                    """
                    UPDATE files
                    SET processing_status = 'pending_vision',
                        processing_error = NULL,
                        updated_at = ?
                    WHERE deleted = 0
                      AND parent_id IS NULL
                      AND content_type = 'image'
                      AND path = ?
                    """,
                    (now, path),
                )
                return int(cur.rowcount or 0)
            cur = conn.execute(
                """
                UPDATE files
                SET processing_status = 'pending_vision',
                    processing_error = NULL,
                    updated_at = ?
                WHERE id IN (
                    SELECT id FROM files
                    WHERE deleted = 0
                      AND parent_id IS NULL
                      AND content_type = 'image'
                      AND processing_status IN ('indexed', 'unchanged', 'error', 'pending_vision')
                    ORDER BY updated_at ASC
                    LIMIT ?
                )
                """,
                (now, limit),
            )
            return int(cur.rowcount or 0)

    def replace_visual_entities(
        self,
        file_id: int,
        entities: list[dict[str, Any]],
    ) -> None:
        resolved = []
        for ent in entities:
            item = dict(ent)
            item["entity_id"] = self.apply_visual_entity_reject(
                file_id,
                str(ent.get("kind") or ""),
                ent.get("bbox"),
                self.resolve_visual_entity_id(str(ent.get("entity_id") or "")),
            )
            resolved.append(item)
        entities = resolved
        now = utc_now()
        with self.connect() as conn:
            conn.execute("DELETE FROM visual_entities WHERE file_id = ?", (file_id,))
            for ent in entities:
                conn.execute(
                    """
                    INSERT INTO visual_entities(
                        file_id, entity_id, kind, label, bbox, embedding, quality, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        file_id,
                        str(ent["entity_id"]),
                        str(ent["kind"]),
                        ent.get("label"),
                        json.dumps(ent.get("bbox")) if ent.get("bbox") is not None else None,
                        encode_embedding(ent.get("embedding") or []),
                        float(ent.get("quality") or 0.0),
                        now,
                    ),
                )
        self._ve_cache_add(entities)

    def _ve_cache_add(self, entities: list[dict[str, Any]]) -> None:
        """Incrementally add newly persisted entities to any already-loaded cache."""
        if not entities:
            return
        with self._ve_cache_lock:
            for ent in entities:
                kind = str(ent.get("kind") or "")
                buckets = self._ve_cache.get(kind)
                if buckets is None:
                    continue
                eid = str(ent.get("entity_id") or "")
                if not eid:
                    continue
                unit = _parse_unit_embedding(ent.get("embedding"))
                if unit is None:
                    continue
                dim = int(unit.shape[0]) if _np is not None else len(unit)
                bucket = buckets.get(dim)
                if bucket is None:
                    bucket = _VisualEntityBucket(dim)
                    buckets[dim] = bucket
                bucket.add(eid, unit)

    def _ensure_ve_cache_loaded(self, kind: str) -> dict[int, _VisualEntityBucket]:
        with self._ve_cache_lock:
            cached = self._ve_cache.get(kind)
            if cached is not None:
                return cached
        with self._ve_load_lock:
            with self._ve_cache_lock:
                cached = self._ve_cache.get(kind)
                if cached is not None:
                    return cached
            # Every stored observation is a candidate: an entity seen from a blurry or
            # side angle must still match a clear later photo. Embeddings are small
            # (128-d faces ~3 KB JSON, 512-d objects ~11 KB). Legacy 16k-d pixel vectors
            # were 200 KB+ each and are skipped here, so they are never loaded.
            with self.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT entity_id, embedding
                    FROM visual_entities
                    WHERE kind = ? AND length(embedding) < 65536
                    """,
                    (kind,),
                ).fetchall()
            buckets: dict[int, _VisualEntityBucket] = {}
            initial_cap = max(64, len(rows))
            for row in rows:
                eid = str(row["entity_id"] or "")
                if not eid:
                    continue
                unit = _parse_unit_embedding(row["embedding"])
                if unit is None:
                    continue
                dim = int(unit.shape[0]) if _np is not None else len(unit)
                bucket = buckets.get(dim)
                if bucket is None:
                    bucket = _VisualEntityBucket(dim, initial_capacity=initial_cap)
                    buckets[dim] = bucket
                bucket.add(eid, unit)
            with self._ve_cache_lock:
                # Preserve any entities inserted while we were loading.
                existing = self._ve_cache.get(kind)
                if existing is not None:
                    return existing
                self._ve_cache[kind] = buckets
                return buckets

    def list_visual_entities_for_file(self, file_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, file_id, entity_id, kind, label, bbox, embedding, quality, updated_at
                FROM visual_entities
                WHERE file_id = ?
                ORDER BY id ASC
                """,
                (file_id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                if item.get("bbox"):
                    try:
                        item["bbox"] = json.loads(item["bbox"])
                    except json.JSONDecodeError:
                        pass
                item["embedding"] = decode_embedding(item.get("embedding"))
                out.append(item)
            return out

    def match_visual_entity(
        self,
        kind: str,
        embedding: list[float],
        *,
        threshold: float,
        exclude_file_id: int | None = None,
        exclude_entity_ids: set[str] | None = None,
    ) -> tuple[str, float] | None:
        """Return (entity_id, score) for best cosine match at/above threshold."""
        if not embedding:
            return None
        unit_q = _parse_unit_embedding(embedding)
        if unit_q is None:
            return None
        dim = int(unit_q.shape[0]) if _np is not None else len(unit_q)
        buckets = self._ensure_ve_cache_loaded(kind)
        skip = {self.resolve_visual_entity_id(eid) for eid in (exclude_entity_ids or set()) if eid}
        with self._ve_cache_lock:
            bucket = buckets.get(dim)
            if bucket is None or bucket.count <= 0:
                return None
            hit = bucket.best_match(unit_q, skip)
        if hit is None:
            return None
        best_id, best_score = hit
        if best_score < threshold:
            return None
        return self.resolve_visual_entity_id(best_id), best_score

    def files_sharing_entity_ids(
        self,
        entity_ids: list[str],
        *,
        exclude_file_id: int | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[FileRecord]:
        ids = [e for e in entity_ids if e]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        params: list[Any] = list(ids)
        kind_clause = ""
        if kind:
            kind_clause = " AND ve.kind = ?"
            params.append(kind)
        exclude_clause = ""
        if exclude_file_id is not None:
            exclude_clause = " AND f.id != ?"
            params.append(exclude_file_id)
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT f.*, COUNT(DISTINCT ve.entity_id) AS shared_entities
                FROM visual_entities ve
                JOIN files f ON f.id = ve.file_id
                WHERE ve.entity_id IN ({placeholders})
                  AND f.deleted = 0
                  AND f.parent_id IS NULL
                  AND COALESCE(f.hidden_duplicate, 0) = 0
                  {kind_clause}
                  {exclude_clause}
                GROUP BY f.id
                ORDER BY shared_entities DESC, f.modified_time DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_file(r) for r in rows if r]  # type: ignore

    def list_visual_detections(self, kind: str | None = None) -> list[dict[str, Any]]:
        """Live person/object detections joined to readable file rows."""
        params: list[Any] = []
        kind_clause = ""
        if kind:
            kind_clause = " AND ve.kind = ?"
            params.append(kind)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT ve.id, ve.file_id, ve.entity_id, ve.kind, ve.label, ve.bbox,
                       ve.quality, f.path, f.filename
                FROM visual_entities ve
                JOIN files f ON f.id = ve.file_id
                WHERE f.deleted = 0
                  AND f.parent_id IS NULL
                  AND COALESCE(f.hidden_duplicate, 0) = 0
                  {kind_clause}
                ORDER BY ve.quality DESC, ve.id ASC
                """,
                params,
            ).fetchall()
        aliases = self.visual_entity_alias_map()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            entity_id = str(item.get("entity_id") or "")
            if entity_id in aliases:
                item["entity_id"] = aliases[entity_id]
            if item.get("bbox"):
                try:
                    item["bbox"] = json.loads(item["bbox"])
                except (TypeError, json.JSONDecodeError):
                    item["bbox"] = None
            out.append(item)
        return out

    def list_visual_detection_embeddings(self, kind: str | None = None) -> dict[int, list[float]]:
        """Live detection embeddings keyed by detection id, with merged IDs resolved."""
        params: list[Any] = []
        kind_clause = ""
        if kind:
            kind_clause = " AND ve.kind = ?"
            params.append(kind)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT ve.id, ve.embedding
                FROM visual_entities ve
                JOIN files f ON f.id = ve.file_id
                WHERE f.deleted = 0
                  AND f.parent_id IS NULL
                  AND COALESCE(f.hidden_duplicate, 0) = 0
                  {kind_clause}
                """,
                params,
            ).fetchall()
        out: dict[int, list[float]] = {}
        for row in rows:
            vec = decode_embedding(row["embedding"])
            if vec:
                out[int(row["id"])] = vec
        return out

    def get_visual_detection(self, detection_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT ve.id, ve.file_id, ve.entity_id, ve.kind, ve.label, ve.bbox,
                       ve.quality, f.path, f.filename, f.deleted
                FROM visual_entities ve
                JOIN files f ON f.id = ve.file_id
                WHERE ve.id = ?
                """,
                (int(detection_id),),
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        if item.get("bbox"):
            try:
                item["bbox"] = json.loads(item["bbox"])
            except (TypeError, json.JSONDecodeError):
                item["bbox"] = None
        return item

    def get_visual_entity_name(self, entity_id: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT name FROM visual_entity_names WHERE entity_id = ?",
                (entity_id,),
            ).fetchone()
        if not row:
            return None
        name = str(row["name"] or "").strip()
        return name or None

    def list_visual_entity_names(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT entity_id, name FROM visual_entity_names"
            ).fetchall()
        return {
            str(row["entity_id"]): str(row["name"]).strip()
            for row in rows
            if str(row["name"] or "").strip()
        }

    def set_visual_entity_name(self, entity_id: str, name: str) -> None:
        cleaned = (name or "").strip()
        if not entity_id or not cleaned:
            raise ValueError("entity_id and name are required")
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO visual_entity_names(entity_id, name, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(entity_id) DO UPDATE SET
                    name = excluded.name,
                    updated_at = excluded.updated_at
                """,
                (entity_id, cleaned, utc_now()),
            )

    def clear_visual_entity_name(self, entity_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM visual_entity_names WHERE entity_id = ?",
                (entity_id,),
            )

    def resolve_visual_entity_id(self, entity_id: str) -> str:
        current = (entity_id or "").strip()
        if not current:
            return current
        return self.visual_entity_alias_map().get(current, current)

    def visual_entity_alias_map(self) -> dict[str, str]:
        """Map every merged ID to the surviving cluster, following alias chains."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT entity_id, canonical_id FROM visual_entity_aliases"
            ).fetchall()
        raw = {
            str(row["entity_id"] or "").strip(): str(row["canonical_id"] or "").strip()
            for row in rows
            if str(row["entity_id"] or "").strip()
        }
        resolved: dict[str, str] = {}
        for start in raw:
            current = start
            seen: set[str] = set()
            while current in raw and current not in seen:
                seen.add(current)
                nxt = raw[current]
                if not nxt or nxt == current:
                    break
                current = nxt
            resolved[start] = current
        return resolved

    def visual_entity_kind(self, entity_id: str) -> str | None:
        canonical = self.resolve_visual_entity_id(entity_id)
        if not canonical:
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT kind FROM visual_entities WHERE entity_id = ? LIMIT 1",
                (canonical,),
            ).fetchone()
        if not row:
            return None
        return str(row["kind"] or "") or None

    def invalidate_visual_entity_cache(self) -> None:
        with self._ve_cache_lock:
            self._ve_cache.clear()

    def merge_visual_entity_ids(self, entity_ids: list[str]) -> dict[str, Any]:
        """Point every selected cluster at one surviving ID."""
        ids = []
        for raw in entity_ids:
            eid = self.resolve_visual_entity_id(str(raw or "").strip())
            if eid and eid not in ids:
                ids.append(eid)
        if len(ids) < 2:
            raise ValueError("Select at least two different IDs")
        with self.connect() as conn:
            counts: dict[str, int] = {}
            kinds: dict[str, str] = {}
            for eid in ids:
                row = conn.execute(
                    """
                    SELECT kind, COUNT(*) AS n
                    FROM visual_entities
                    WHERE entity_id = ?
                    GROUP BY kind
                    """,
                    (eid,),
                ).fetchone()
                if not row:
                    raise ValueError(f"Unknown cluster {eid}")
                kinds[eid] = str(row["kind"])
                counts[eid] = int(row["n"])
            if len(set(kinds.values())) != 1:
                raise ValueError("Only clusters of the same kind can be merged")
            canonical = sorted(ids, key=lambda eid: (-counts[eid], eid))[0]
            others = [eid for eid in ids if eid != canonical]
            now = utc_now()
            file_ids: set[int] = set()
            for eid in ids:
                for row in conn.execute(
                    "SELECT DISTINCT file_id FROM visual_entities WHERE entity_id = ?",
                    (eid,),
                ):
                    file_ids.add(int(row["file_id"]))
            for eid in others:
                conn.execute(
                    "UPDATE visual_entities SET entity_id = ?, updated_at = ? WHERE entity_id = ?",
                    (canonical, now, eid),
                )
                conn.execute(
                    """
                    INSERT INTO visual_entity_aliases(entity_id, canonical_id, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(entity_id) DO UPDATE SET
                        canonical_id = excluded.canonical_id,
                        updated_at = excluded.updated_at
                    """,
                    (eid, canonical, now),
                )
                conn.execute(
                    """
                    UPDATE visual_entity_aliases
                    SET canonical_id = ?, updated_at = ?
                    WHERE canonical_id = ?
                    """,
                    (canonical, now, eid),
                )
            names = {
                str(row["entity_id"]): str(row["name"]).strip()
                for row in conn.execute(
                    f"SELECT entity_id, name FROM visual_entity_names WHERE entity_id IN ({','.join('?' for _ in ids)})",
                    ids,
                )
                if str(row["name"] or "").strip()
            }
        self.invalidate_visual_entity_cache()
        kept_name = names.get(canonical) or next((names[eid] for eid in others if eid in names), "")
        if kept_name:
            self.set_visual_entity_name(canonical, kept_name)
        for eid in others:
            self.clear_visual_entity_name(eid)
        return {
            "canonical_id": canonical,
            "merged_ids": others,
            "kind": kinds[canonical],
            "name": kept_name,
            "file_ids": sorted(file_ids),
        }

    @staticmethod
    def _bbox_tuple(raw: Any) -> tuple[float, float, float, float] | None:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                return None
        if not isinstance(raw, (list, tuple)) or len(raw) < 4:
            return None
        try:
            return (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
        except (TypeError, ValueError):
            return None

    @classmethod
    def _bbox_iou(cls, left: Any, right: Any) -> float:
        a = cls._bbox_tuple(left)
        b = cls._bbox_tuple(right)
        if a is None or b is None:
            return 0.0
        ax, ay, aw, ah = a
        bx, by, bw, bh = b
        if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
            return 0.0
        ix1 = max(ax, bx)
        iy1 = max(ay, by)
        ix2 = min(ax + aw, bx + bw)
        iy2 = min(ay + ah, by + bh)
        inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        union = aw * ah + bw * bh - inter
        return inter / union if union > 0 else 0.0

    @staticmethod
    def _bbox_key(raw: Any) -> str:
        parsed = FSIRepository._bbox_tuple(raw)
        if parsed is None:
            return ""
        return json.dumps([round(v, 5) for v in parsed])

    def apply_visual_entity_reject(
        self,
        file_id: int,
        kind: str,
        bbox: Any,
        entity_id: str,
    ) -> str:
        assigned = self.resolve_visual_entity_id(entity_id)
        if not assigned or not kind:
            return assigned
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT bbox, entity_id, new_entity_id
                FROM visual_entity_rejects
                WHERE file_id = ? AND kind = ?
                """,
                (int(file_id), kind),
            ).fetchall()
        best_iou = 0.0
        replacement = ""
        for row in rows:
            rejected = self.resolve_visual_entity_id(str(row["entity_id"] or ""))
            if rejected != assigned:
                continue
            iou = self._bbox_iou(bbox, row["bbox"])
            if iou >= 0.5 and iou >= best_iou:
                best_iou = iou
                replacement = self.resolve_visual_entity_id(str(row["new_entity_id"] or ""))
        return replacement or assigned

    def split_visual_detections(
        self,
        entity_id: str,
        detection_ids: list[int],
        *,
        threshold: float,
    ) -> dict[str, Any]:
        """Move checked detections off this cluster and remember the rejection."""
        canonical = self.resolve_visual_entity_id(entity_id)
        wanted = []
        for raw in detection_ids:
            try:
                det_id = int(raw)
            except (TypeError, ValueError):
                continue
            if det_id not in wanted:
                wanted.append(det_id)
        if not wanted:
            raise ValueError("Check at least one mismatch")
        moved: list[dict[str, Any]] = []
        file_ids: set[int] = set()
        now = utc_now()
        for det_id in wanted:
            det = self.get_visual_detection(det_id)
            if not det or int(det.get("deleted") or 0):
                raise ValueError(f"Unknown detection {det_id}")
            current = self.resolve_visual_entity_id(str(det.get("entity_id") or ""))
            if current != canonical:
                raise ValueError("Every checked photo must belong to this ID")
            kind = str(det.get("kind") or "")
            with self.connect() as conn:
                row = conn.execute(
                    "SELECT embedding FROM visual_entities WHERE id = ?",
                    (det_id,),
                ).fetchone()
            embedding = decode_embedding(row["embedding"]) if row else []
            matched = self.match_visual_entity(
                kind,
                list(embedding or []),
                threshold=threshold,
                exclude_entity_ids={canonical},
            )
            if matched:
                new_id = matched[0]
            else:
                digest = hashlib.sha1(
                    f"split:{det_id}:{canonical}".encode()
                ).hexdigest()[:10]
                prefix = "person_" if kind == "person" else "object_"
                new_id = f"{prefix}{digest}"
            bbox_key = self._bbox_key(det.get("bbox"))
            with self.connect() as conn:
                conn.execute(
                    "UPDATE visual_entities SET entity_id = ?, updated_at = ? WHERE id = ?",
                    (new_id, now, det_id),
                )
                conn.execute(
                    """
                    INSERT INTO visual_entity_rejects(
                        file_id, kind, bbox, entity_id, new_entity_id, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(file_id, kind, bbox, entity_id) DO UPDATE SET
                        new_entity_id = excluded.new_entity_id,
                        updated_at = excluded.updated_at
                    """,
                    (
                        int(det["file_id"]),
                        kind,
                        bbox_key,
                        canonical,
                        new_id,
                        now,
                    ),
                )
            self.invalidate_visual_entity_cache()
            file_ids.add(int(det["file_id"]))
            moved.append(
                {
                    "detection_id": det_id,
                    "file_id": int(det["file_id"]),
                    "from_id": canonical,
                    "entity_id": new_id,
                    "path": det.get("path"),
                }
            )
        return {
            "entity_id": canonical,
            "moved": moved,
            "file_ids": sorted(file_ids),
        }

    def list_pending_rag_deletes(self, limit: int = 50) -> list[FileRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM files
                WHERE rag_status = 'pending_delete'
                   OR (deleted = 1 AND qdrant_document_id IS NOT NULL)
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_file(r) for r in rows if r]  # type: ignore

    def set_rag_status(
        self,
        file_id: int,
        status: str,
        qdrant_document_id: str | None = None,
        error: str | None = None,
    ) -> None:
        with self.connect() as conn:
            if qdrant_document_id is not None:
                conn.execute(
                    """
                    UPDATE files
                    SET rag_status = ?, qdrant_document_id = ?, processing_error = COALESCE(?, processing_error), updated_at = ?
                    WHERE id = ?
                    """,
                    (status, qdrant_document_id, error, utc_now(), file_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE files
                    SET rag_status = ?, processing_error = COALESCE(?, processing_error), updated_at = ?
                    WHERE id = ?
                    """,
                    (status, error, utc_now(), file_id),
                )

    def mark_rag_deleted_batch(self, file_ids: list[int]) -> None:
        """Mark files as RAG-deleted and clear qdrant_document_id in one transaction."""
        ids = [int(fid) for fid in file_ids if fid is not None]
        if not ids:
            return
        now = utc_now()
        with self.connect() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"""
                    UPDATE files
                    SET rag_status = 'deleted',
                        qdrant_document_id = NULL,
                        updated_at = ?
                    WHERE id IN ({placeholders})
                    """,
                    [now, *chunk],
                )

    def get_rag_delete_targets_by_paths(
        self, paths: list[str]
    ) -> dict[str, tuple[int, str | None]]:
        """Return {path: (file_id, qdrant_document_id)} for a batch of paths."""
        uniq = list(dict.fromkeys(p for p in paths if p))
        if not uniq:
            return {}
        out: dict[str, tuple[int, str | None]] = {}
        with self.connect() as conn:
            for start in range(0, len(uniq), 500):
                chunk = uniq[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT id, path, qdrant_document_id
                    FROM files
                    WHERE path IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    doc_id = row["qdrant_document_id"]
                    out[str(row["path"])] = (
                        int(row["id"]),
                        str(doc_id) if doc_id else None,
                    )
        return out

    def active_file_signatures(
        self,
    ) -> dict[str, tuple[int | None, str | None, str | None]]:
        """Return {path: (size, modified_time, processing_status, processing_error)} for active root files."""
        out: dict[str, tuple[int | None, str | None, str | None]] = {}
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT path, size, modified_time, processing_status, processing_error
                FROM files
                WHERE deleted = 0 AND parent_id IS NULL
                """
            ).fetchall()
            for r in rows:
                out[str(r["path"])] = (
                    int(r["size"]) if r["size"] is not None else None,
                    str(r["modified_time"]) if r["modified_time"] is not None else None,
                    str(r["processing_status"])
                    if r["processing_status"] is not None
                    else None,
                    str(r["processing_error"]) if r["processing_error"] is not None else None,
                )
        return out

    def index_rows_for_catchup(self) -> dict[str, dict[str, Any]]:
        """Active root-file rows used by the home RAG catch-up scan."""
        out: dict[str, dict[str, Any]] = {}
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT path, deleted, processing_status, processing_error,
                       processing_failures, processing_permanent, rag_status,
                       content_type
                FROM files
                WHERE parent_id IS NULL
                """
            ).fetchall()
            for r in rows:
                out[str(r["path"])] = {
                    "deleted": int(r["deleted"] or 0),
                    "processing_status": str(r["processing_status"] or ""),
                    "processing_error": r["processing_error"],
                    "processing_failures": int(r["processing_failures"] or 0),
                    "processing_permanent": int(r["processing_permanent"] or 0),
                    "rag_status": str(r["rag_status"] or ""),
                    "content_type": str(r["content_type"] or ""),
                }
        return out

    def reset_file_for_reingest(self, path: str) -> None:
        """Clear ignore/failure blocks so a catch-up scan can retry the file."""
        now = utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE files
                SET deleted = 0,
                    processing_status = 'discovered',
                    processing_error = NULL,
                    processing_failures = 0,
                    processing_permanent = 0,
                    rag_status = CASE
                        WHEN rag_status IN ('indexed', 'skipped') THEN rag_status
                        ELSE 'pending'
                    END,
                    updated_at = ?
                WHERE path = ? AND parent_id IS NULL
                """,
                (now, path),
            )

    def blocked_error_signatures(self) -> dict[str, tuple[int | None, str | None]]:
        """Files in error that scans must not requeue unless size/mtime changed.

        Blocked = permanent (cannot ever decode) or failed PROCESSING_FAILURE_LIMIT times.
        """
        out: dict[str, tuple[int | None, str | None]] = {}
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT path, size, modified_time FROM files
                WHERE deleted = 0 AND parent_id IS NULL AND processing_status = 'error'
                  AND (processing_permanent = 1 OR processing_failures >= ?)
                """,
                (PROCESSING_FAILURE_LIMIT,),
            ).fetchall()
            for r in rows:
                out[str(r["path"])] = (
                    int(r["size"]) if r["size"] is not None else None,
                    str(r["modified_time"]) if r["modified_time"] is not None else None,
                )
        return out

    def stats(
        self,
        *,
        vision_pipeline: bool = False,
        vision_max_image_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Index progress with per-stage credit.

        Each file is one unit of work. Job-queue rows are reported separately
        and do not move the progress bar. Within each pipeline category, a file
        that has *started* counts halfway through that category; when the
        category finishes it counts fully.

        Without vision (one category — index):
          discovered/queued → 0.0
          processing        → 0.5   (started)
          indexed/…         → 1.0   (complete)

        With vision (two equal categories — index, then vision):
          discovered/queued     → 0.0
          processing            → 0.25  (index started)
          pending_vision        → 0.5   (index complete)
          processing_vision     → 0.75  (vision started)
          indexed/unchanged/…   → 1.0   (vision complete)
        """
        with self.connect() as conn:
            # Single covering-index scan yields total, by_status, by_rag, and errors
            # in one pass instead of four full table scans.
            by_status: dict[Any, int] = {}
            by_rag: dict[Any, int] = {}
            total = 0
            for r in conn.execute(
                """
                SELECT processing_status, rag_status, COUNT(*) AS c
                FROM files WHERE deleted = 0 AND parent_id IS NULL
                GROUP BY processing_status, rag_status
                """
            ):
                cnt = int(r["c"])
                total += cnt
                ps = r["processing_status"]
                rs = r["rag_status"]
                by_status[ps] = by_status.get(ps, 0) + cnt
                by_rag[rs] = by_rag.get(rs, 0) + cnt
            stub_waiting = 0
            if vision_pipeline:
                from marvinos_common.vision_text import is_real_vision_description

                size_limit = int(vision_max_image_bytes or 0)
                for row in conn.execute(
                    """
                    SELECT image_description, size, processing_status
                    FROM files
                    WHERE deleted = 0
                      AND parent_id IS NULL
                      AND content_type = 'image'
                      AND processing_status IN ('indexed', 'unchanged', 'error')
                    """
                ):
                    if is_real_vision_description(row["image_description"]):
                        continue
                    size = int(row["size"]) if row["size"] is not None else 0
                    if size_limit > 0 and size > size_limit:
                        continue
                    stub_waiting += 1
                    status_name = str(row["processing_status"] or "")
                    if status_name in by_status and by_status[status_name] > 0:
                        by_status[status_name] -= 1
                if stub_waiting:
                    by_status["pending_vision"] = (
                        int(by_status.get("pending_vision", 0)) + stub_waiting
                    )
            errors = int(by_status.get("error", 0))
            pending_jobs = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM jobs WHERE status = 'pending'"
                ).fetchone()["c"]
            )
            processing_jobs = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM jobs WHERE status = 'processing'"
                ).fetchone()["c"]
            )
            # Read state on the same connection — nested connect() re-enters the
            # process RLock and holds the DB lock far longer under writer load.
            def _state(key: str) -> str | None:
                row = conn.execute(
                    "SELECT value FROM index_state WHERE key = ?", (key,)
                ).fetchone()
                return row["value"] if row else None

            last_scan = _state("last_successful_scan")
            monitor = _state("monitor_status") or "unknown"
            paused_raw = _state("indexing_paused")

            if vision_pipeline:
                # Two categories (index, vision), each worth 0.5 of a file.
                status_credit = {
                    "discovered": 0.0,
                    "queued": 0.0,
                    "processing": 0.25,  # index started → half of index category
                    "pending_vision": 0.5,  # index complete
                    "processing_vision": 0.75,  # vision started → half of vision
                    "indexed": 1.0,
                    "unchanged": 1.0,
                    "error": 1.0,
                }
            else:
                status_credit = {
                    "discovered": 0.0,
                    "queued": 0.0,
                    "processing": 0.5,  # index started
                    "pending_vision": 0.5,  # treat as index-complete if seen
                    "processing_vision": 0.75,
                    "indexed": 1.0,
                    "unchanged": 1.0,
                    "error": 1.0,
                }

            earned = 0.0
            for status_name, count in by_status.items():
                credit = float(status_credit.get(str(status_name), 0.0))
                earned += credit * int(count)

            work_total = float(total)
            if work_total <= 0:
                progress_percent = 100.0
                waiting_percent = 0.0
                remaining = 0.0
            else:
                remaining = max(0.0, work_total - earned)
                progress_percent = round(100.0 * earned / work_total, 1)
                waiting_percent = round(100.0 * remaining / work_total, 1)
                # A few half-finished vision files can round to 100.0 while work remains.
                if remaining > 0 and progress_percent >= 100.0:
                    progress_percent = 99.9
                    waiting_percent = 0.1

            files_done = sum(
                int(by_status.get(s, 0)) for s in ("indexed", "unchanged", "error")
            )
            files_pending_status = sum(
                int(by_status.get(s, 0))
                for s in (
                    "discovered",
                    "queued",
                    "processing",
                    "pending_vision",
                    "processing_vision",
                )
            )
            accounted = files_done + files_pending_status
            if int(total) > accounted:
                files_pending_status += int(total) - accounted
            files_waiting = int(files_pending_status)
            vision_waiting = int(by_status.get("pending_vision", 0)) + int(
                by_status.get("processing_vision", 0)
            )
            rag_waiting = (
                int(by_rag.get("pending", 0))
                + int(by_rag.get("stale", 0))
                + int(by_rag.get("error", 0))
                + int(by_rag.get("indexing", 0))
                + int(by_rag.get("pending_upsert", 0))
            )
            stage_counts = {
                "not_started": int(by_status.get("discovered", 0))
                + int(by_status.get("queued", 0)),
                "index_started": int(by_status.get("processing", 0)),
                "index_complete": int(by_status.get("pending_vision", 0)),
                "vision_started": int(by_status.get("processing_vision", 0)),
                "complete": files_done,
            }

            # ETA from independent vision/RAG averages × their queues (not file-count credit).
            # Workers share hosts with exclusive locks, so stage ETAs are summed.
            def _avg_seconds(stage: str) -> float | None:
                raw = _state(f"{stage}_avg_seconds")
                if raw not in (None, ""):
                    try:
                        val = float(raw)
                        if val > 0:
                            return val
                    except (TypeError, ValueError):
                        pass
                if stage == "vision":
                    return 120.0
                if stage == "rag":
                    return 25.0
                return None

            def _parallel_workers(stage: str) -> int:
                raw = _state(f"{stage}_parallel_workers")
                try:
                    return max(1, int(raw or "1"))
                except (TypeError, ValueError):
                    return 1

            def _endpoint_avgs(stage: str) -> list[dict]:
                raw = _state(f"{stage}_endpoint_avg_json")
                if not raw:
                    return []
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError, json.JSONDecodeError):
                    return []
                if not isinstance(data, dict):
                    return []
                out: list[dict] = []
                for url, info in data.items():
                    if not isinstance(url, str) or not url or not isinstance(info, dict):
                        continue
                    try:
                        avg = float(info.get("avg"))
                    except (TypeError, ValueError):
                        continue
                    if avg <= 0:
                        continue
                    try:
                        n = int(info.get("n") or 0)
                    except (TypeError, ValueError):
                        n = 0
                    last = None
                    try:
                        if info.get("last") is not None:
                            last = round(float(info.get("last")), 2)
                    except (TypeError, ValueError):
                        last = None
                    row = {
                        "url": url.rstrip("/"),
                        "avg_seconds": round(avg, 2),
                        "samples": n,
                    }
                    if last is not None and last > 0:
                        row["last_seconds"] = last
                    out.append(row)
                out.sort(key=lambda item: str(item.get("url") or ""))
                return out

            vision_avg_seconds = _avg_seconds("vision")
            rag_avg_seconds = _avg_seconds("rag")
            vision_workers = _parallel_workers("vision")
            rag_workers = _parallel_workers("rag")
            eta_vision_seconds: int | None = None
            eta_rag_seconds: int | None = None
            eta_seconds: int | None = None
            if vision_waiting > 0 and vision_avg_seconds is not None:
                eta_vision_seconds = int(
                    round(vision_waiting * vision_avg_seconds / vision_workers)
                )
            if rag_waiting > 0 and rag_avg_seconds is not None:
                eta_rag_seconds = int(
                    round(rag_waiting * rag_avg_seconds / rag_workers)
                )
            if eta_vision_seconds is not None or eta_rag_seconds is not None:
                eta_seconds = int(eta_vision_seconds or 0) + int(eta_rag_seconds or 0)

            # Legacy FS throughput field kept for UI compatibility. Full jobs-table
            # window scans were multi-second on large queues and made /status miss
            # the desktop 8s timeout ("API offline"). Primary ETA uses stage EMAs.
            index_rate_per_minute: float | None = None
            rate_window_minutes = 5

            return {
                "total_files": total,
                "by_status": by_status,
                "by_rag_status": by_rag,
                "errors": errors,
                "pending_jobs": pending_jobs + processing_jobs,
                "files_done": files_done,
                "files_pending_status": files_pending_status,
                "files_waiting": files_waiting,
                "vision_waiting": vision_waiting,
                "rag_waiting": rag_waiting,
                "progress_percent": progress_percent,
                "waiting_percent": waiting_percent,
                "progress_earned": round(earned, 2),
                "progress_work_total": round(work_total, 2),
                "progress_remaining": round(remaining, 2),
                "progress_stages": stage_counts,
                "vision_pipeline": vision_pipeline,
                "index_rate_per_minute": index_rate_per_minute,
                "eta_seconds": eta_seconds,
                "eta_vision_seconds": eta_vision_seconds,
                "eta_rag_seconds": eta_rag_seconds,
                "vision_avg_seconds": (
                    round(vision_avg_seconds, 2) if vision_avg_seconds is not None else None
                ),
                "rag_avg_seconds": (
                    round(rag_avg_seconds, 2) if rag_avg_seconds is not None else None
                ),
                "vision_endpoint_avgs": _endpoint_avgs("vision"),
                "rag_endpoint_avgs": _endpoint_avgs("rag"),
                "eta_window_minutes": rate_window_minutes if remaining > 0.05 else None,
                "last_successful_scan": last_scan,
                "monitor_status": monitor,
                "indexing_paused": self._truthy_state(paused_raw),
                "indexing_yielded": self.indexing_yielded(),
                "indexing_held": self.indexing_held(),
            }

    def set_state(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO index_state(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def get_state(self, key: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM index_state WHERE key = ?", (key,)
            ).fetchone()
            return row["value"] if row else None

    def set_stage_parallel_workers(self, stage: str, workers: int) -> None:
        stage = (stage or "").strip().lower()
        if stage not in {"vision", "rag"}:
            return
        self.set_state(f"{stage}_parallel_workers", str(max(1, int(workers))))

    def _stage_parallel_workers(self, stage: str) -> int:
        raw = self.get_state(f"{stage}_parallel_workers")
        try:
            return max(1, int(raw or "1"))
        except (TypeError, ValueError):
            return 1

    def record_stage_duration(
        self,
        stage: str,
        seconds: float,
        *,
        endpoint: str | None = None,
    ) -> None:
        """Update EMA of per-item wall time for vision or rag completions.

        When ``endpoint`` is set, also refresh that host's per-URL EMA used by
        the Files UI next to the countdown.
        """
        stage = (stage or "").strip().lower()
        if stage not in {"vision", "rag"}:
            return
        try:
            sample = float(seconds)
        except (TypeError, ValueError):
            return
        if sample < 0:
            return
        # Cap pathological outliers so one hung job doesn't wreck ETA.
        sample = min(sample, 3600.0)
        key = f"{stage}_avg_seconds"
        count_key = f"{stage}_avg_samples"
        ep_key = f"{stage}_endpoint_avg_json"
        alpha = 0.12
        ep_url = (endpoint or "").strip().rstrip("/")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM index_state WHERE key = ?", (key,)
            ).fetchone()
            prev = None
            if row and row["value"] not in (None, ""):
                try:
                    prev = float(row["value"])
                except (TypeError, ValueError):
                    prev = None
            avg = sample if prev is None else (alpha * sample + (1.0 - alpha) * prev)
            conn.execute(
                """
                INSERT INTO index_state(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, f"{avg:.6f}"),
            )
            crow = conn.execute(
                "SELECT value FROM index_state WHERE key = ?", (count_key,)
            ).fetchone()
            try:
                n = int(crow["value"]) if crow and crow["value"] else 0
            except (TypeError, ValueError):
                n = 0
            conn.execute(
                """
                INSERT INTO index_state(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (count_key, str(n + 1)),
            )
            if ep_url:
                ep_row = conn.execute(
                    "SELECT value FROM index_state WHERE key = ?", (ep_key,)
                ).fetchone()
                ep_map: dict = {}
                if ep_row and ep_row["value"]:
                    try:
                        parsed = json.loads(ep_row["value"])
                        if isinstance(parsed, dict):
                            ep_map = parsed
                    except (TypeError, ValueError, json.JSONDecodeError):
                        ep_map = {}
                cur = ep_map.get(ep_url) if isinstance(ep_map.get(ep_url), dict) else {}
                try:
                    prev_ep = float(cur["avg"]) if cur.get("avg") is not None else None
                except (TypeError, ValueError):
                    prev_ep = None
                try:
                    ep_n = int(cur.get("n") or 0)
                except (TypeError, ValueError):
                    ep_n = 0
                ep_avg = (
                    sample
                    if prev_ep is None
                    else (alpha * sample + (1.0 - alpha) * prev_ep)
                )
                ep_map[ep_url] = {
                    "avg": round(ep_avg, 3),
                    "n": ep_n + 1,
                    "last": round(sample, 3),
                }
                conn.execute(
                    """
                    INSERT INTO index_state(key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (ep_key, json.dumps(ep_map, separators=(",", ":"))),
                )

    def prune_endpoint_averages(
        self,
        *,
        keep_urls: Iterable[str] | None = None,
        drop_urls: Iterable[str] | None = None,
    ) -> int:
        """Drop stale per-URL EMAs after fleet unlink / GPU remap.

        Prefer ``keep_urls`` (active endpoints). ``drop_urls`` removes specific
        hosts (and is applied even when keep_urls is set).
        Returns the number of URL entries removed across vision+rag maps.
        """
        keep: set[str] | None = None
        if keep_urls is not None:
            keep = {str(u).strip().rstrip("/") for u in keep_urls if str(u).strip()}
        drop = {str(u).strip().rstrip("/") for u in (drop_urls or []) if str(u).strip()}
        removed = 0
        with self.connect() as conn:
            for stage in ("vision", "rag"):
                key = f"{stage}_endpoint_avg_json"
                row = conn.execute(
                    "SELECT value FROM index_state WHERE key = ?", (key,)
                ).fetchone()
                if not row or not row["value"]:
                    continue
                try:
                    data = json.loads(row["value"])
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                new_map: dict = {}
                for url, info in data.items():
                    u = str(url).rstrip("/")
                    if drop and u in drop:
                        removed += 1
                        continue
                    if keep is not None and u not in keep:
                        removed += 1
                        continue
                    new_map[url] = info
                if new_map == data:
                    continue
                conn.execute(
                    """
                    INSERT INTO index_state(key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, json.dumps(new_map, separators=(",", ":"))),
                )
        return removed

    def _endpoint_stage_averages(self, stage: str) -> list[dict]:
        """Per-Ollama-URL EMA samples for Files countdown display."""
        stage = (stage or "").strip().lower()
        raw = self.get_state(f"{stage}_endpoint_avg_json")
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        if not isinstance(data, dict):
            return []
        out: list[dict] = []
        for url, info in data.items():
            if not isinstance(url, str) or not url:
                continue
            if not isinstance(info, dict):
                continue
            try:
                avg = float(info.get("avg"))
            except (TypeError, ValueError):
                continue
            if avg <= 0:
                continue
            try:
                n = int(info.get("n") or 0)
            except (TypeError, ValueError):
                n = 0
            last = None
            try:
                if info.get("last") is not None:
                    last = round(float(info.get("last")), 2)
            except (TypeError, ValueError):
                last = None
            row = {
                "url": url.rstrip("/"),
                "avg_seconds": round(avg, 2),
                "samples": n,
            }
            if last is not None and last > 0:
                row["last_seconds"] = last
            out.append(row)
        out.sort(key=lambda row: str(row.get("url") or ""))
        return out

    def _stage_avg_seconds(self, stage: str) -> float | None:
        """EMA seconds/item for a stage, with sane cold-start defaults."""
        stage = (stage or "").strip().lower()
        raw = self.get_state(f"{stage}_avg_seconds")
        if raw not in (None, ""):
            try:
                val = float(raw)
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
        # Cold start until workers report timings.
        if stage == "vision":
            return 120.0
        if stage == "rag":
            return 25.0
        return None

    @staticmethod
    def _truthy_state(value: str | None) -> bool:
        return (value or "").strip().lower() in {"1", "true", "yes", "on", "paused"}

    def indexing_paused(self) -> bool:
        """True when Files UI (or API) has paused FS/RAG/vision workers."""
        return self._truthy_state(self.get_state("indexing_paused"))

    def set_indexing_paused(self, paused: bool) -> None:
        self.set_state("indexing_paused", "1" if paused else "")

    def indexing_yielded(self) -> bool:
        """True while an interactive Search/Ask GPU lease (or grace) is active."""
        raw = (self.get_state("indexing_yield_until") or "").strip()
        if not raw:
            return False
        try:
            until = float(raw)
        except ValueError:
            return False
        return time.time() < until

    def indexing_held(self) -> bool:
        """True when indexers must not claim new work.

        Manual pause, interactive Search/Ask yield, or an active GPU session lease.
        """
        if self.indexing_paused() or self.indexing_yielded():
            return True
        try:
            from marvinos_common.gpu_session import active as gpu_session_active

            return gpu_session_active()
        except Exception:
            return False

    def _write_yield_until(self, until: float) -> None:
        self.set_state("indexing_yield_until", f"{until:.3f}")

    def refresh_interactive_yield(self) -> None:
        """Extend the crash-safe lease while File API still holds interactive work."""
        with self._yield_lock:
            if self._yield_holders <= 0:
                return
            self._write_yield_until(time.time() + INTERACTIVE_YIELD_LEASE_SEC)

    def _yield_refresh_loop(self) -> None:
        while not self._yield_refresh_stop.wait(INTERACTIVE_YIELD_REFRESH_SEC):
            try:
                self.refresh_interactive_yield()
            except Exception:
                pass

    def _ensure_yield_refresh_thread(self) -> None:
        thread = self._yield_refresh_thread
        if thread is not None and thread.is_alive():
            return
        self._yield_refresh_stop.clear()
        thread = threading.Thread(
            target=self._yield_refresh_loop,
            name="marvinos-interactive-yield",
            daemon=True,
        )
        self._yield_refresh_thread = thread
        thread.start()

    def begin_interactive_yield(self) -> None:
        """Stop new indexer claims for the duration of a GPU Search/Ask."""
        with self._yield_lock:
            self._yield_holders += 1
            self._write_yield_until(time.time() + INTERACTIVE_YIELD_LEASE_SEC)
            self._ensure_yield_refresh_thread()

    def end_interactive_yield(self) -> None:
        """Drop one interactive holder; keep a short grace lease when idle."""
        with self._yield_lock:
            if self._yield_holders > 0:
                self._yield_holders -= 1
            if self._yield_holders <= 0:
                self._yield_holders = 0
                self._yield_refresh_stop.set()
                self._write_yield_until(time.time() + INTERACTIVE_YIELD_GRACE_SEC)

    @contextmanager
    def interactive_yield(self) -> Iterator[None]:
        self.begin_interactive_yield()
        try:
            yield
        finally:
            self.end_interactive_yield()

    @staticmethod
    def _self_write_paths(path: str) -> list[str]:
        """Canonical path plus common tool temp companions (e.g. exiftool)."""
        p = (path or "").strip()
        if not p:
            return []
        out = [p]
        # exiftool may emit path_exiftool_tmp then move onto path
        if not p.endswith("_exiftool_tmp"):
            out.append(p + "_exiftool_tmp")
        elif p.endswith("_exiftool_tmp"):
            out.append(p[: -len("_exiftool_tmp")])
        # de-dupe preserve order
        seen: set[str] = set()
        uniq: list[str] = []
        for item in out:
            if item not in seen:
                seen.add(item)
                uniq.append(item)
        return uniq

    def mark_self_write(self, path: str, *, ttl_seconds: float = 90.0) -> None:
        """Record that we modified this path so FS echo events are ignored.

        Stores the stamp time and current mtime_ns (when available). Also drops
        any pending/processing index or move jobs for this path and companions.
        """
        now = datetime.now(timezone.utc)
        stamped_at = now.replace(microsecond=0).isoformat()
        expires = now.timestamp() + max(5.0, float(ttl_seconds))
        expires_at = datetime.fromtimestamp(expires, tz=timezone.utc).replace(
            microsecond=0
        ).isoformat()
        mtime_ns: int | None = None
        try:
            mtime_ns = int(Path(path).stat().st_mtime_ns)
        except OSError:
            mtime_ns = None

        paths = self._self_write_paths(path)
        with self.connect() as conn:
            for p in paths:
                # Prefer destination file's mtime when marking a temp companion.
                mt = mtime_ns
                if p != path:
                    try:
                        mt = int(Path(p).stat().st_mtime_ns)
                    except OSError:
                        mt = mtime_ns
                conn.execute(
                    """
                    INSERT INTO self_writes(path, stamped_at, mtime_ns, expires_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        stamped_at = excluded.stamped_at,
                        mtime_ns = excluded.mtime_ns,
                        expires_at = excluded.expires_at
                    """,
                    (p, stamped_at, mt, expires_at),
                )
            # Remove echo jobs already queued for these paths
            placeholders = ",".join("?" for _ in paths)
            conn.execute(
                f"""
                DELETE FROM jobs
                WHERE status IN ('pending', 'processing')
                  AND job_type IN ('index', 'move', 'reprocess')
                  AND path IN ({placeholders})
                """,
                paths,
            )
            # Also drop move jobs whose payload dest matches
            rows = conn.execute(
                """
                SELECT id, payload FROM jobs
                WHERE status IN ('pending', 'processing') AND job_type = 'move'
                """
            ).fetchall()
            for row in rows:
                try:
                    dest = json.loads(row["payload"] or "{}").get("dest")
                except json.JSONDecodeError:
                    dest = None
                if dest and dest in paths:
                    conn.execute("DELETE FROM jobs WHERE id = ?", (row["id"],))

    def is_self_write(self, path: str, *, now: datetime | None = None) -> bool:
        """True when path (or companion) was recently written by our own pipeline."""
        paths = self._self_write_paths(path)
        if not paths:
            return False
        clock = now or datetime.now(timezone.utc)
        now_iso = clock.replace(microsecond=0).isoformat()
        with self.connect() as conn:
            # prune expired
            conn.execute("DELETE FROM self_writes WHERE expires_at < ?", (now_iso,))
            placeholders = ",".join("?" for _ in paths)
            rows = conn.execute(
                f"""
                SELECT path, stamped_at, mtime_ns, expires_at
                FROM self_writes
                WHERE path IN ({placeholders}) AND expires_at >= ?
                """,
                [*paths, now_iso],
            ).fetchall()
            if not rows:
                return False

            file_mtime: int | None = None
            try:
                file_mtime = int(Path(path).stat().st_mtime_ns)
            except OSError:
                file_mtime = None

            for row in rows:
                # Match by recorded mtime when we can observe the file.
                stored_mt = row["mtime_ns"]
                if file_mtime is not None and stored_mt is not None:
                    if int(stored_mt) == file_mtime:
                        return True
                    # Allow small skew from tool rewrite / FS precision
                    if abs(int(stored_mt) - file_mtime) < 2_000_000_000:  # 2s
                        return True
                # Fall back: still inside the stamp window
                return True
        return False

    def enqueue_job(
        self,
        job_type: str,
        path: str,
        payload: dict[str, Any] | None = None,
        max_attempts: int = 3,
        available_at: str | None = None,
    ) -> None:
        # Suppress FS-echo index/move work for files we just wrote ourselves.
        # Manual reprocess is allowed through.
        if job_type in ("index", "move") and self.is_self_write(path):
            return
        if job_type == "move" and payload:
            dest = payload.get("dest")
            if dest and self.is_self_write(str(dest)):
                return
        now = utc_now()
        with self.connect() as conn:
            # Replace duplicate pending/processing jobs for same path+type
            conn.execute(
                """
                DELETE FROM jobs
                WHERE job_type = ? AND path = ? AND status IN ('pending', 'processing')
                """,
                (job_type, path),
            )
            conn.execute(
                """
                INSERT INTO jobs(job_type, path, payload, status, attempts, max_attempts, created_at, updated_at, available_at)
                VALUES (?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                """,
                (
                    job_type,
                    path,
                    json.dumps(payload or {}),
                    max_attempts,
                    now,
                    now,
                    available_at or now,
                ),
            )

    def enqueue_jobs_batch(
        self,
        job_type: str,
        paths: list[str],
        payload: dict[str, Any] | None = None,
        *,
        max_attempts: int = 3,
        available_at: str | None = None,
    ) -> int:
        """Batch-enqueue jobs in one transaction, skipping paths already pending/processing."""
        uniq = list(dict.fromkeys(p for p in paths if p))
        if not uniq:
            return 0
        now = utc_now()
        avail = available_at or now
        payload_json = json.dumps(payload or {})
        inserted = 0
        with self.connect() as conn:
            for start in range(0, len(uniq), 500):
                chunk = uniq[start : start + 500]
                ph = ",".join("?" for _ in chunk)
                existing_rows = conn.execute(
                    f"""
                    SELECT path FROM jobs
                    WHERE job_type = ? AND status IN ('pending', 'processing')
                      AND path IN ({ph})
                    """,
                    [job_type, *chunk],
                ).fetchall()
                already = {str(r["path"]) for r in existing_rows}
                to_insert = [
                    (job_type, p, payload_json, max_attempts, now, now, avail)
                    for p in chunk
                    if p not in already
                ]
                if to_insert:
                    conn.executemany(
                        """
                        INSERT INTO jobs(
                            job_type, path, payload, status, attempts,
                            max_attempts, created_at, updated_at, available_at
                        ) VALUES (?, ?, ?, 'pending', 0, ?, ?, ?, ?)
                        """,
                        to_insert,
                    )
                    inserted += len(to_insert)
        return inserted

    def purge_hidden_jobs(self) -> int:
        """Drop queued jobs for hidden paths (any '/.' component)."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM jobs
                WHERE status IN ('pending', 'processing')
                  AND path LIKE '%/.%'
                """
            )
            return int(cur.rowcount or 0)

    def drop_jobs_under_prefix(self, prefix: str) -> int:
        """Drop pending index/vision/RAG jobs for an excluded file or directory."""
        pref = (prefix or "").rstrip("/")
        if not pref:
            return 0
        with self.connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM jobs
                WHERE status = 'pending'
                  AND job_type != 'rag_delete'
                  AND (path = ? OR path LIKE ?)
                """,
                (pref, f"{pref}/%"),
            )
            return int(cur.rowcount or 0)

    def claim_next_job(self, job_types: list[str] | None = None) -> JobRecord | None:
        now = utc_now()
        with self.connect() as conn:
            if job_types:
                placeholders = ",".join("?" for _ in job_types)
                row = conn.execute(
                    f"""
                    SELECT * FROM jobs
                    WHERE status = 'pending' AND available_at <= ? AND job_type IN ({placeholders})
                    ORDER BY id
                    LIMIT 1
                    """,
                    [now, *job_types],
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'pending' AND available_at <= ?
                    ORDER BY id
                    LIMIT 1
                    """,
                    (now,),
                ).fetchone()
            if not row:
                return None
            cur = conn.execute(
                """
                UPDATE jobs SET status = 'processing', attempts = attempts + 1, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (now, row["id"]),
            )
            if int(cur.rowcount or 0) != 1:
                return None
            data = dict(row)
            data["attempts"] = int(data["attempts"]) + 1
            data["status"] = "processing"
            data["updated_at"] = now
            return JobRecord(**{k: data[k] for k in JobRecord.__dataclass_fields__ if k in data})

    def complete_job(self, job_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'done', updated_at = ? WHERE id = ?",
                (utc_now(), job_id),
            )

    def claim_jobs_batch(
        self, job_types: list[str] | None = None, limit: int = 200
    ) -> list[JobRecord]:
        """Claim up to `limit` pending jobs in a single transaction."""
        lim = max(1, int(limit))
        now = utc_now()
        with self.connect() as conn:
            if job_types:
                placeholders = ",".join("?" for _ in job_types)
                rows = conn.execute(
                    f"""
                    SELECT * FROM jobs
                    WHERE status = 'pending' AND available_at <= ? AND job_type IN ({placeholders})
                    ORDER BY id
                    LIMIT ?
                    """,
                    [now, *job_types, lim],
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'pending' AND available_at <= ?
                    ORDER BY id
                    LIMIT ?
                    """,
                    (now, lim),
                ).fetchall()
            if not rows:
                return []
            ids = [int(r["id"]) for r in rows]
            id_ph = ",".join("?" for _ in ids)
            conn.execute(
                f"""
                UPDATE jobs SET status = 'processing', attempts = attempts + 1, updated_at = ?
                WHERE id IN ({id_ph}) AND status = 'pending'
                """,
                [now, *ids],
            )
            claimed: list[JobRecord] = []
            for row in rows:
                data = dict(row)
                data["attempts"] = int(data["attempts"]) + 1
                data["status"] = "processing"
                data["updated_at"] = now
                claimed.append(
                    JobRecord(
                        **{
                            k: data[k]
                            for k in JobRecord.__dataclass_fields__
                            if k in data
                        }
                    )
                )
            return claimed

    def complete_jobs_batch(self, job_ids: list[int]) -> None:
        ids = [int(jid) for jid in job_ids if jid is not None]
        if not ids:
            return
        now = utc_now()
        with self.connect() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"UPDATE jobs SET status = 'done', updated_at = ? WHERE id IN ({placeholders})",
                    [now, *chunk],
                )

    def fail_job(self, job_id: int, error: str, retry: bool = True) -> None:
        now = utc_now()
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row:
                return
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            if retry and attempts < max_attempts:
                # exponential-ish backoff in seconds encoded as ISO by delaying available_at
                delay = min(300, 2 ** attempts)
                available = datetime.now(timezone.utc).timestamp() + delay
                available_at = datetime.fromtimestamp(available, tz=timezone.utc).replace(
                    microsecond=0
                ).isoformat()
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'pending', last_error = ?, updated_at = ?, available_at = ?
                    WHERE id = ?
                    """,
                    (error[:2000], now, available_at, job_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'error', last_error = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (error[:2000], now, job_id),
                )

    def release_job_wait(
        self,
        job_id: int,
        reason: str,
        *,
        delay_seconds: float = 0.5,
    ) -> None:
        """Return a claimed job to pending without burning an attempt.

        Claim increments ``attempts``; admission waits (GPU concurrency, vision
        exclusive lock, fair-share) must undo that so busy endpoints cannot
        push jobs into permanent ``error`` after three waits.
        """
        now = utc_now()
        delay = max(0.0, float(delay_seconds))
        available = datetime.now(timezone.utc).timestamp() + delay
        available_at = (
            datetime.fromtimestamp(available, tz=timezone.utc)
            .replace(microsecond=0)
            .isoformat()
        )
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = 'pending',
                    attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                    last_error = ?,
                    updated_at = ?,
                    available_at = ?
                WHERE id = ? AND status = 'processing'
                """,
                ((reason or "")[:2000], now, available_at, int(job_id)),
            )

    def requeue_admission_wait_errors(self) -> dict[str, int]:
        """Reset jobs that hit permanent error only from admission/GPU waits."""
        now = utc_now()
        # SQL LIKE keeps this O(index scan) instead of loading every error row.
        clauses = " OR ".join(
            "lower(COALESCE(last_error, '')) LIKE ?"
            for _ in _ADMISSION_WAIT_ERROR_MARKERS
        )
        like_params = [f"%{m.lower()}%" for m in _ADMISSION_WAIT_ERROR_MARKERS]
        with self.connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE jobs
                SET status = 'pending',
                    attempts = 0,
                    available_at = ?,
                    updated_at = ?,
                    last_error = NULL
                WHERE status = 'error' AND ({clauses})
                """,
                [now, now, *like_params],
            )
            return {"requeued_jobs": int(cur.rowcount or 0)}

    def reclaim_stale_jobs(
        self,
        job_types: list[str],
        *,
        older_than_seconds: float | None = None,
        reason: str = "stale processing job reclaimed",
    ) -> dict[str, int]:
        """Requeue or fail jobs left in 'processing' after a crash/timeout.

        When older_than_seconds is None (service startup), all 'processing' rows
        for the given job_types are reclaimed immediately.
        """
        if not job_types:
            return {"requeued": 0, "errored": 0, "total": 0}
        now = utc_now()
        placeholders = ",".join("?" for _ in job_types)
        time_clause = ""
        params_base: list[Any] = list(job_types)
        if older_than_seconds is not None:
            older_than_seconds = max(60.0, float(older_than_seconds))
            cutoff = (
                datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
            ).replace(microsecond=0).isoformat()
            time_clause = " AND updated_at < ?"
            params_base.append(cutoff)

        requeued = 0
        errored = 0
        with self.connect() as conn:
            cur_req = conn.execute(
                f"""
                UPDATE jobs
                SET status = 'pending',
                    available_at = ?,
                    updated_at = ?,
                    last_error = ?
                WHERE status = 'processing'
                  AND job_type IN ({placeholders})
                  AND attempts < max_attempts
                  {time_clause}
                """,
                [now, now, reason[:2000], *params_base],
            )
            requeued = int(cur_req.rowcount or 0)

            err_msg = f"{reason} (max attempts reached)"
            cur_err = conn.execute(
                f"""
                UPDATE jobs
                SET status = 'error',
                    updated_at = ?,
                    last_error = ?
                WHERE status = 'processing'
                  AND job_type IN ({placeholders})
                  AND attempts >= max_attempts
                  {time_clause}
                """,
                [now, err_msg[:2000], *params_base],
            )
            errored = int(cur_err.rowcount or 0)
        return {"requeued": requeued, "errored": errored, "total": requeued + errored}

    def reclaim_stale_rag_indexing(
        self, *, older_than_seconds: float | None = None
    ) -> int:
        """Reset files stuck in rag_status='indexing' back to 'pending'."""
        now = utc_now()
        with self.connect() as conn:
            if older_than_seconds is None:
                cur = conn.execute(
                    """
                    UPDATE files
                    SET rag_status = 'pending', updated_at = ?
                    WHERE deleted = 0 AND rag_status = 'indexing'
                    """,
                    (now,),
                )
            else:
                older_than_seconds = max(60.0, float(older_than_seconds))
                cutoff = (
                    datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
                ).replace(microsecond=0).isoformat()
                cur = conn.execute(
                    """
                    UPDATE files
                    SET rag_status = 'pending', updated_at = ?
                    WHERE deleted = 0 AND rag_status = 'indexing' AND updated_at < ?
                    """,
                    (now, cutoff),
                )
            return int(cur.rowcount or 0)

    def all_active_paths(self) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT path FROM files WHERE deleted = 0").fetchall()
            return {r["path"] for r in rows}

    def wipe_files(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM files")
            conn.execute("DELETE FROM files_fts")

    def files_needing_reprocess(self, prompt_name: str, current_version: str) -> list[FileRecord]:
        column = (
            "summary_prompt_version"
            if prompt_name.startswith("text_summary")
            else "vision_prompt_version"
        )
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND ({column} IS NULL OR {column} != ?)
                LIMIT 1000
                """,
                (current_version,),
            ).fetchall()
            return [self._row_to_file(r) for r in rows if r]  # type: ignore

    def queue_polluted_brand_reprocess(
        self,
        leak_terms: list[str] | None = None,
        limit: int = 5000,
        path_prefixes: list[str] | None = None,
    ) -> int:
        """Queue reprocess for rows whose tags/summary mention brand leak terms."""
        terms = [t.lower() for t in (leak_terms or ["marvinos", "marvin", "fitlab"])]
        clauses: list[str] = []
        params: list[Any] = []
        for term in terms:
            like = f"%{term}%"
            clauses.append("(lower(COALESCE(tags, '')) LIKE ? OR lower(COALESCE(summary, '')) LIKE ?)")
            params.extend([like, like])
        where = " OR ".join(clauses) if clauses else "0"
        prefix_sql = ""
        if path_prefixes:
            parts = []
            for prefix in path_prefixes:
                parts.append("path = ? OR path LIKE ?")
                root = prefix.rstrip("/")
                params.extend([root, f"{root}/%"])
            prefix_sql = " AND (" + " OR ".join(parts) + ")"
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT path FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND ({where})
                  {prefix_sql}
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
        count = 0
        for row in rows:
            self.enqueue_job(
                "reprocess",
                row["path"],
                {"reason": "polluted_brand_leak"},
            )
            count += 1
        return count

    def materialize_structured_fact_cards(self, limit: int = 10000) -> int:
        """Seed non-v3 cards as identity + attributed [[section:lines]] YAML."""
        from marvinos_common.yaml_doc import chunk_text_for_yaml

        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, path, filename, content_type, modified_time, summary,
                       tags, image_description, document_date, fact_card, extracted_text
                FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND (
                    fact_card IS NULL
                    OR fact_card = ''
                    OR lower(fact_card) NOT LIKE '%fact_card_version: llm-v3%'
                  )
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            updated = 0
            for row in rows:
                existing = (row["fact_card"] or "").lower()
                if "fact_card_version: llm-v3" in existing:
                    continue
                # Keep llm-v2 cards until LLM refresh; context_builder bridges them.
                if "fact_card_version: llm-v2" in existing and "[[section:lines]]" in existing:
                    continue
                if "fact_card_version: llm-v2" in existing:
                    continue
                tags: list[str] = []
                if row["tags"]:
                    try:
                        parsed = json.loads(row["tags"])
                        if isinstance(parsed, list):
                            tags = [
                                str(t)
                                for t in parsed
                                if t and ":" not in str(t)
                            ][:16]
                    except json.JSONDecodeError:
                        tags = []
                summary = (row["summary"] or row["image_description"] or "").replace(
                    "\n", " "
                ).strip()[:600]
                subject = Path(row["filename"] or "document").stem.replace(".", " ").replace("_", " ")
                fact_text = summary[:512] if summary else "no attributed facts yet"
                parts = [
                    "[[section:identity]]",
                    "fact_card_version: seed-v3",
                    f"filename: {row['filename']}",
                    f"path: {row['path']}",
                    f"content_type: {row['content_type'] or ''}",
                    f"modified_time: {row['modified_time'] or ''}",
                    f"document_date: {row['document_date'] or ''}",
                    f"subjects: {subject}",
                    f"keywords: {', '.join(tags)}",
                    f"summary: {summary}",
                    "",
                    "[[section:lines]]",
                    f"- subjects: [{subject}] | kind: fact | text: {fact_text}",
                ]
                for idx, chunk in enumerate(
                    chunk_text_for_yaml(row["extracted_text"] or "", chunk_chars=1200, max_chunks=40)
                ):
                    parts.extend(
                        [
                            "",
                            f"[[section:chunk:{idx}]]",
                            f"subjects: [{subject}]",
                            chunk.strip(),
                        ]
                    )
                card = "\n".join(parts).strip() + "\n"
                conn.execute(
                    """
                    UPDATE files
                    SET fact_card = ?, fact_card_fts = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (card, _sanitize_fact_card_for_fts(card), utc_now(), row["id"]),
                )
                updated += 1
            return updated

    def queue_thin_fact_card_reprocess(
        self,
        limit: int = 5000,
        path_prefixes: list[str] | None = None,
    ) -> int:
        """Queue reprocess for rows without llm-v3 subject-attributed fact cards."""
        params: list[Any] = []
        prefix_sql = ""
        if path_prefixes:
            parts = []
            for prefix in path_prefixes:
                parts.append("path = ? OR path LIKE ?")
                root = prefix.rstrip("/")
                params.extend([root, f"{root}/%"])
            prefix_sql = " AND (" + " OR ".join(parts) + ")"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT path FROM files
                WHERE deleted = 0
                  AND parent_id IS NULL
                  AND content_type IN ('text', 'document', 'image', 'audio', 'video')
                  AND (fact_card IS NULL OR fact_card = '')
                  {prefix_sql}
                ORDER BY
                  CASE content_type
                    WHEN 'document' THEN 0
                    WHEN 'text' THEN 1
                    ELSE 2
                  END,
                  updated_at DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        count = 0
        for row in rows:
            self.enqueue_job(
                "reprocess",
                row["path"],
                {"reason": "thin_fact_card"},
            )
            count += 1
        return count

    # Hard ceiling so a pathological DB cannot OOM the API. Ack-all / counts use this.
    FAILED_QUEUE_HARD_MAX = 100_000
    # Default UI page size; status badge must not treat this as the universe.
    FAILED_QUEUE_DEFAULT_LIMIT = 500

    def list_failed_queue(
        self,
        limit: int | None = 500,
        *,
        keys_only: bool = False,
    ) -> dict[str, Any]:
        """Return failed jobs and failed file rows for inspection and selective retry.

        ``limit=None`` returns every failure up to ``FAILED_QUEUE_HARD_MAX`` (for
        ack-all / accurate counts). ``keys_only`` omits error text to keep that
        path lighter.
        """
        if limit is None:
            fetch_limit = self.FAILED_QUEUE_HARD_MAX
            truncate_to: int | None = None
        else:
            fetch_limit = max(1, min(self.FAILED_QUEUE_HARD_MAX, int(limit)))
            truncate_to = fetch_limit
        with self.connect() as conn:
            job_rows = conn.execute(
                """
                SELECT id, job_type, path, attempts, max_attempts, last_error, updated_at
                FROM jobs
                WHERE status = 'error'
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (fetch_limit,),
            ).fetchall()
            proc_rows = conn.execute(
                """
                SELECT id, path, filename, extension, content_type, processing_error, updated_at,
                       processing_failures, processing_permanent
                FROM files
                WHERE deleted = 0 AND parent_id IS NULL AND processing_status = 'error'
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (fetch_limit,),
            ).fetchall()
            rag_rows = conn.execute(
                """
                SELECT id, path, filename, extension, content_type, processing_error, updated_at
                FROM files
                WHERE deleted = 0 AND parent_id IS NULL AND rag_status = 'error'
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                (fetch_limit,),
            ).fetchall()
            jobs_total = int(
                conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'error'").fetchone()[0]
            )
            proc_total = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM files
                    WHERE deleted = 0 AND parent_id IS NULL AND processing_status = 'error'
                    """
                ).fetchone()[0]
            )
            rag_total = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM files
                    WHERE deleted = 0 AND parent_id IS NULL AND rag_status = 'error'
                    """
                ).fetchone()[0]
            )

        items: list[dict[str, Any]] = []
        rag_job_paths: set[str] = set()
        for r in job_rows:
            p = str(r["path"] or "")
            jt = str(r["job_type"] or "job")
            if jt == "rag_index" and p:
                rag_job_paths.add(p)
            row = {
                "source": "job",
                "job_id": int(r["id"]),
                "file_id": None,
                "job_type": jt,
                "path": p,
                "filename": Path(p).name if p else "",
                "attempts": int(r["attempts"] or 0),
                "max_attempts": int(r["max_attempts"] or 3),
                "updated_at": str(r["updated_at"] or ""),
            }
            if not keys_only:
                row["error"] = str(r["last_error"] or "")
            items.append(row)
        for r in proc_rows:
            p = str(r["path"] or "")
            row = {
                "source": "file_processing",
                "job_id": None,
                "file_id": int(r["id"]),
                "job_type": f"processing ({r['content_type'] or 'file'})",
                "path": p,
                "filename": str(r["filename"] or (Path(p).name if p else "")),
                "attempts": int(r["processing_failures"] or 0),
                "max_attempts": PROCESSING_FAILURE_LIMIT,
                "updated_at": str(r["updated_at"] or ""),
            }
            if not keys_only:
                row["error"] = (
                    ("[permanent] " if int(r["processing_permanent"] or 0) else "")
                    + str(r["processing_error"] or "")
                )
            items.append(row)
        extra_rag = 0
        for r in rag_rows:
            p = str(r["path"] or "")
            if p and p in rag_job_paths:
                continue
            extra_rag += 1
            row = {
                "source": "file_rag",
                "job_id": None,
                "file_id": int(r["id"]),
                "job_type": "rag_index",
                "path": p,
                "filename": str(r["filename"] or (Path(p).name if p else "")),
                "attempts": None,
                "max_attempts": None,
                "updated_at": str(r["updated_at"] or ""),
            }
            if not keys_only:
                row["error"] = str(r["processing_error"] or "")
            items.append(row)

        items.sort(key=lambda it: str(it.get("updated_at") or ""), reverse=True)
        # Approximate distinct failures: jobs + processing + rag rows not already
        # covered by a rag_index job (same dedupe as the item list).
        rag_job_count = int(
            sum(1 for r in job_rows if str(r["job_type"] or "") == "rag_index")
        )
        # Scale rag-without-job estimate when the job query was truncated.
        db_total_est = jobs_total + proc_total + max(0, rag_total - rag_job_count)
        truncated = (
            jobs_total > len(job_rows)
            or proc_total > len(proc_rows)
            or rag_total > len(rag_rows)
            or (truncate_to is not None and len(items) > truncate_to)
        )
        out_items = items if truncate_to is None else items[:truncate_to]
        return {
            "items": out_items,
            "counts": {
                "total": len(items) if truncate_to is None else len(out_items),
                "jobs": len(job_rows),
                "processing": len(proc_rows),
                "rag": extra_rag,
                "jobs_db": jobs_total,
                "processing_db": proc_total,
                "rag_db": rag_total,
                "db_total_est": db_total_est,
                "truncated": truncated,
                "hard_max": self.FAILED_QUEUE_HARD_MAX,
            },
        }

    def requeue_failed_items(
        self,
        items: list[dict[str, Any]] | None = None,
        all_failed: bool = False,
    ) -> dict[str, int]:
        """Reset selected (or all) failed jobs and error file rows back to pending."""
        now = utc_now()
        requeued_jobs = 0
        requeued_files = 0
        enqueued = 0

        def _ensure_job(conn: sqlite3.Connection, job_type: str, path: str, payload: str) -> int:
            types = ("reprocess", "index") if job_type == "reprocess" else (job_type,)
            placeholders = ",".join("?" for _ in types)
            exists = conn.execute(
                f"SELECT 1 FROM jobs WHERE job_type IN ({placeholders}) AND path = ? AND status IN ('pending', 'processing') LIMIT 1",
                (*types, path),
            ).fetchone()
            if exists:
                return 0
            conn.execute(
                """
                INSERT INTO jobs(job_type, path, payload, status, attempts, max_attempts, created_at, updated_at, available_at)
                VALUES (?, ?, ?, 'pending', 0, 3, ?, ?, ?)
                """,
                (job_type, path, payload, now, now, now),
            )
            return 1

        with self.connect() as conn:
            if all_failed:
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'pending', attempts = 0, available_at = ?, updated_at = ?, last_error = NULL
                    WHERE status = 'error'
                    """,
                    (now, now),
                )
                requeued_jobs += cur.rowcount

                rag_rows = conn.execute(
                    "SELECT id, path FROM files WHERE deleted = 0 AND parent_id IS NULL AND rag_status = 'error'"
                ).fetchall()
                for r in rag_rows:
                    conn.execute(
                        "UPDATE files SET rag_status = 'pending', updated_at = ? WHERE id = ?",
                        (now, r["id"]),
                    )
                    requeued_files += 1
                    enqueued += _ensure_job(conn, "rag_index", str(r["path"]), "{}")

                proc_rows = conn.execute(
                    "SELECT id, path FROM files WHERE deleted = 0 AND parent_id IS NULL AND processing_status = 'error'"
                ).fetchall()
                for r in proc_rows:
                    conn.execute(
                        "UPDATE files SET processing_status = 'discovered', processing_error = NULL, processing_failures = 0, processing_permanent = 0, updated_at = ? WHERE id = ?",
                        (now, r["id"]),
                    )
                    requeued_files += 1
                    enqueued += _ensure_job(
                        conn, "reprocess", str(r["path"]), '{"reason":"manual_retry_failed"}'
                    )
            else:
                for it in items or []:
                    source = str(it.get("source") or "")
                    path = str(it.get("path") or "")
                    job_id = it.get("job_id")
                    file_id = it.get("file_id")
                    if source == "job" and job_id is not None:
                        row = conn.execute(
                            "SELECT id, job_type, path FROM jobs WHERE id = ?",
                            (int(job_id),),
                        ).fetchone()
                        if row:
                            cur = conn.execute(
                                """
                                UPDATE jobs
                                SET status = 'pending', attempts = 0, available_at = ?, updated_at = ?, last_error = NULL
                                WHERE id = ?
                                """,
                                (now, now, int(row["id"])),
                            )
                            requeued_jobs += cur.rowcount
                            p = str(row["path"] or path)
                            if row["job_type"] == "rag_index" and p:
                                cur2 = conn.execute(
                                    "UPDATE files SET rag_status = 'pending', updated_at = ? WHERE path = ? AND rag_status = 'error'",
                                    (now, p),
                                )
                                requeued_files += cur2.rowcount
                    elif source == "file_rag":
                        if file_id is not None:
                            row = conn.execute(
                                "SELECT id, path FROM files WHERE id = ?", (int(file_id),)
                            ).fetchone()
                        elif path:
                            row = conn.execute(
                                "SELECT id, path FROM files WHERE path = ?", (path,)
                            ).fetchone()
                        else:
                            row = None
                        if row:
                            conn.execute(
                                "UPDATE files SET rag_status = 'pending', updated_at = ? WHERE id = ?",
                                (now, int(row["id"])),
                            )
                            requeued_files += 1
                            cur_j = conn.execute(
                                """
                                UPDATE jobs
                                SET status = 'pending', attempts = 0, available_at = ?, updated_at = ?, last_error = NULL
                                WHERE job_type = 'rag_index' AND path = ? AND status = 'error'
                                """,
                                (now, now, str(row["path"])),
                            )
                            requeued_jobs += cur_j.rowcount
                            enqueued += _ensure_job(conn, "rag_index", str(row["path"]), "{}")
                    elif source == "file_processing":
                        if file_id is not None:
                            row = conn.execute(
                                "SELECT id, path FROM files WHERE id = ?", (int(file_id),)
                            ).fetchone()
                        elif path:
                            row = conn.execute(
                                "SELECT id, path FROM files WHERE path = ?", (path,)
                            ).fetchone()
                        else:
                            row = None
                        if row:
                            conn.execute(
                                "UPDATE files SET processing_status = 'discovered', processing_error = NULL, processing_failures = 0, processing_permanent = 0, updated_at = ? WHERE id = ?",
                                (now, int(row["id"])),
                            )
                            requeued_files += 1
                            enqueued += _ensure_job(
                                conn,
                                "reprocess",
                                str(row["path"]),
                                '{"reason":"manual_retry_failed"}',
                            )

        return {
            "requeued_jobs": requeued_jobs,
            "requeued_files": requeued_files,
            "enqueued": enqueued,
        }
