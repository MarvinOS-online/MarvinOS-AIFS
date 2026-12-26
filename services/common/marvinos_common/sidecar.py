from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SIDECAR_SUFFIX = ".marvinos.json"
SIDECAR_SCHEMA_VERSION = 1

_LOCK_GUARD = threading.Lock()
_SHA256_LOCKS: dict[str, threading.Lock] = {}


def sha256_lock(digest: str) -> threading.Lock:
    """Return a per-SHA-256 lock to serialize rapid double-copy races."""
    key = (digest or "").strip().lower()
    with _LOCK_GUARD:
        lock = _SHA256_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _SHA256_LOCKS[key] = lock
        return lock


def sidecar_path_for(file_path: Path) -> Path:
    """Return the hidden dot-file sidecar path for `file_path`."""
    return file_path.parent / f".{file_path.name}{SIDECAR_SUFFIX}"


def companion_path_for_sidecar(sidecar_path: Path) -> Path | None:
    """Return the content file that a `.<name>.marvinos.json` sidecar belongs to."""
    name = sidecar_path.name
    if not name.startswith(".") or not name.endswith(SIDECAR_SUFFIX):
        return None
    content_name = name[1 : -len(SIDECAR_SUFFIX)]
    if not content_name:
        return None
    return sidecar_path.parent / content_name


def path_is_index_supported(
    path: Path,
    scan_roots: list[Path],
    *,
    exclusions: set[str],
    exclude_hidden: bool = True,
    path_prefixes: list[str] | None = None,
) -> bool:
    """True when `path` lives in a directory MarvinOS indexes."""
    from marvinos_common.util import should_exclude

    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    under_root = False
    for root in scan_roots:
        try:
            base = root.resolve() if root.exists() else root
            resolved.relative_to(base)
            under_root = True
            break
        except (OSError, ValueError):
            continue
    if not under_root:
        return False
    return not should_exclude(
        path,
        exclusions,
        exclude_hidden=exclude_hidden,
        path_prefixes=path_prefixes,
    )


def drop_sidecar(file_path: Path) -> bool:
    """Remove the hidden sidecar next to `file_path`, if present."""
    target = sidecar_path_for(file_path)
    try:
        target.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def read_sidecar(
    sidecar_path: Path,
    *,
    expected_sha256: str | None = None,
    expected_model: str | None = None,
) -> dict[str, Any] | None:
    """Load and validate a JSON embedding sidecar, returning None if invalid."""
    if not sidecar_path.is_file():
        return None
    try:
        data = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    digest = str(data.get("sha256") or "").strip().lower()
    if not digest:
        return None
    if expected_sha256 and digest != expected_sha256.strip().lower():
        return None
    if expected_model and str(data.get("model") or "").strip() != expected_model.strip():
        return None
    chunks = data.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        return None
    for ch in chunks:
        if not isinstance(ch, dict):
            return None
        vec = ch.get("vector")
        if not isinstance(vec, list) or not vec:
            return None
    try:
        data["record_version"] = int(data.get("record_version") or 0)
    except (TypeError, ValueError):
        data["record_version"] = 0
    return data


def write_sidecar(
    file_path: Path,
    *,
    sha256: str,
    model: str,
    chunks: list[dict[str, Any]],
    record_version: int = 0,
) -> Path:
    """Atomically write the hidden dot-file embedding sidecar next to `file_path`."""
    target = sidecar_path_for(file_path)
    vector_size = len(chunks[0]["vector"]) if chunks and chunks[0].get("vector") else 0
    payload = {
        "schema_version": SIDECAR_SCHEMA_VERSION,
        "record_version": int(record_version or 0),
        "sha256": sha256.strip().lower(),
        "model": model or "",
        "vector_size": vector_size,
        "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "chunks": chunks,
    }
    raw = json.dumps(payload, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{file_path.name}.",
        suffix=".tmp",
        dir=str(file_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        try:
            st = os.stat(file_path)
            # Mirror source rights without any execute/special bits; ensure owner rw.
            mode = (st.st_mode & 0o666) | 0o600
            os.chmod(tmp_name, mode)
            os.chown(tmp_name, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def read_vision_sidecar(
    file_path: Path,
    *,
    expected_sha256: str | None = None,
    expected_model: str | None = None,
) -> dict[str, Any] | None:
    """Load and validate vision metadata from `.<filename>.marvinos.json`."""
    sidecar_path = sidecar_path_for(file_path)
    if not sidecar_path.is_file():
        return None
    try:
        data = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if expected_sha256 and str(data.get("sha256") or "") != expected_sha256:
        return None
    vision = data.get("vision")
    if not isinstance(vision, dict):
        return None
    if expected_model and str(vision.get("model") or "").strip() != expected_model.strip():
        return None
    from marvinos_common.vision_text import is_real_vision_description

    if not is_real_vision_description(str(vision.get("image_description") or "")):
        return None
    return vision


def write_vision_sidecar(
    file_path: Path,
    *,
    sha256: str,
    model: str,
    image_description: str,
    summary: str,
    tags: list[str] | str,
    fact_card: str,
    vision_prompt_version: str | None = None,
) -> Path:
    """Atomically write/merge vision metadata into `.<filename>.marvinos.json`."""
    target = sidecar_path_for(file_path)
    payload: dict[str, Any] = {}
    if target.is_file():
        try:
            existing = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and str(existing.get("sha256") or "") == sha256:
                payload = existing
        except (OSError, ValueError):
            payload = {}
    from marvinos_common.vision_text import is_real_vision_description

    if not is_real_vision_description(image_description):
        raise ValueError("vision sidecar requires a real image description")
    payload.setdefault("schema_version", SIDECAR_SCHEMA_VERSION)
    payload["sha256"] = sha256
    payload["filename"] = file_path.name
    payload["vision"] = {
        "model": model,
        "image_description": image_description,
        "summary": summary,
        "tags": tags,
        "fact_card": fact_card,
        "vision_prompt_version": vision_prompt_version,
        "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    raw = json.dumps(payload, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{file_path.name}.",
        suffix=".tmp",
        dir=str(file_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
        try:
            st = os.stat(file_path)
            mode = (st.st_mode & 0o666) | 0o600
            os.chmod(tmp_name, mode)
            os.chown(tmp_name, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def find_matching_sidecar(
    file_path: Path,
    sha256: str,
    *,
    known_sidecar_paths: list[str] | None = None,
    sibling_file_paths: list[str] | None = None,
    expected_model: str | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    """Locate a valid JSON sidecar whose sha256 matches `sha256`."""
    candidates: list[Path] = [sidecar_path_for(file_path)]
    for p in known_sidecar_paths or []:
        if p:
            candidates.append(Path(p))
    for p in sibling_file_paths or []:
        if p:
            candidates.append(sidecar_path_for(Path(p)))

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        data = read_sidecar(cand, expected_sha256=sha256, expected_model=expected_model)
        if data is not None:
            return cand, data
    return None
