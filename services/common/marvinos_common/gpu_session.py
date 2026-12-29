"""Host-wide GPU session lease for Ollama work.

Apps acquire a lease through File API. While that lease is active:

- indexers stop claiming new GPU work
- local Ollama generate/chat/embed waits unless the caller presents the lease
- File API refuses other Ollama-backed routes
- the peer gateway refuses new inbound fleet Ollama GPU requests
- Whisper and TTS stay available

The lease is a crash-safe file. The holder refreshes it; an abandoned lease
expires on its own. The user Pause indexing control is separate.
"""

from __future__ import annotations

import contextvars
import fcntl
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

LEASE_HEADER = "X-MarvinOS-Gpu-Lease"
DEFAULT_PATH = "/var/lib/marvinos/gpu-session.json"
DEFAULT_TTL_SEC = 45.0
MIN_TTL_SEC = 15.0
MAX_TTL_SEC = 120.0
_EXCEPT = ("whisper", "tts")

_request_lease: contextvars.ContextVar[str] = contextvars.ContextVar(
    "marvinos_gpu_session_lease", default=""
)


def session_path() -> Path:
    override = (os.environ.get("MARVINOS_GPU_SESSION_PATH") or "").strip()
    return Path(override or DEFAULT_PATH)


def bind_request_lease(lease_id: str | None) -> contextvars.Token[str]:
    return _request_lease.set((lease_id or "").strip())


def reset_request_lease(token: contextvars.Token[str]) -> None:
    _request_lease.reset(token)


def current_request_lease() -> str:
    return (_request_lease.get() or "").strip()


def _clamp_ttl(ttl_sec: float | None) -> float:
    try:
        value = float(ttl_sec) if ttl_sec is not None else DEFAULT_TTL_SEC
    except (TypeError, ValueError):
        value = DEFAULT_TTL_SEC
    return max(MIN_TTL_SEC, min(MAX_TTL_SEC, value))


def _read_unlocked(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    lease_id = str(data.get("lease_id") or "").strip()
    if not lease_id:
        return None
    try:
        expires_at = float(data.get("expires_at") or 0)
    except (TypeError, ValueError):
        return None
    if expires_at <= time.time():
        return None
    data["lease_id"] = lease_id
    data["expires_at"] = expires_at
    return data


def _write_unlocked(path: Path, payload: dict[str, Any] | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if payload is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)


def _with_lock(write: bool):
    path = session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        os.chmod(lock_path, 0o666)
    except OSError:
        pass
    fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
    return path, fd


def _unlock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def read_session() -> dict[str, Any] | None:
    path, fd = _with_lock(False)
    try:
        return _read_unlocked(path)
    finally:
        _unlock(fd)


def active() -> bool:
    return read_session() is not None


def public_status() -> dict[str, Any]:
    session = read_session()
    if session is None:
        return {
            "active": False,
            "owner": "",
            "reason": "",
            "expires_at": 0,
            "except": list(_EXCEPT),
        }
    return {
        "active": True,
        "owner": str(session.get("owner") or ""),
        "reason": str(session.get("reason") or ""),
        "uid": session.get("uid"),
        "expires_at": session.get("expires_at"),
        "except": list(_EXCEPT),
    }


def lease_matches(lease_id: str | None) -> bool:
    session = read_session()
    if session is None:
        return False
    presented = (lease_id or "").strip()
    return bool(presented) and presented == str(session.get("lease_id") or "")


def current_request_allowed() -> bool:
    session = read_session()
    if session is None:
        return True
    if session.get("exclusive"):
        # Deep thinking has handed the card to Magnitude; nobody may reload Ollama.
        return False
    return lease_matches(current_request_lease())


def set_exclusive(lease_id: str, exclusive: bool) -> dict[str, Any]:
    presented = (lease_id or "").strip()
    path, fd = _with_lock(True)
    try:
        current = _read_unlocked(path)
        if current is None or str(current.get("lease_id") or "") != presented:
            raise PermissionError("GPU session lease is not active")
        if exclusive:
            current["exclusive"] = True
        else:
            current.pop("exclusive", None)
        _write_unlocked(path, current)
        return dict(current)
    finally:
        _unlock(fd)


def blocks_current_request() -> bool:
    return not current_request_allowed()


def wait_until_allowed(*, poll_sec: float = 0.25) -> None:
    """Block local Ollama work until the session ends or this caller holds it."""
    while blocks_current_request():
        time.sleep(max(0.05, float(poll_sec)))


def acquire(
    *,
    owner: str,
    reason: str = "",
    uid: int | None = None,
    ttl_sec: float | None = None,
) -> dict[str, Any]:
    clean_owner = (owner or "").strip()
    if not clean_owner:
        raise ValueError("owner is required")
    ttl = _clamp_ttl(ttl_sec)
    now = time.time()
    path, fd = _with_lock(True)
    try:
        current = _read_unlocked(path)
        if current is not None:
            same_owner = str(current.get("owner") or "") == clean_owner
            same_uid = uid is None or current.get("uid") in {None, uid}
            if not (same_owner and same_uid):
                raise PermissionError(
                    f"GPU session held by {current.get('owner') or 'another app'}"
                )
            current["reason"] = (reason or current.get("reason") or "").strip()
            current["expires_at"] = now + ttl
            current["refreshed_at"] = now
            _write_unlocked(path, current)
            return dict(current)
        payload = {
            "lease_id": secrets.token_hex(16),
            "owner": clean_owner,
            "reason": (reason or "").strip(),
            "uid": uid,
            "acquired_at": now,
            "refreshed_at": now,
            "expires_at": now + ttl,
            "except": list(_EXCEPT),
        }
        _write_unlocked(path, payload)
        return dict(payload)
    finally:
        _unlock(fd)


def refresh(lease_id: str, *, ttl_sec: float | None = None) -> dict[str, Any]:
    presented = (lease_id or "").strip()
    if not presented:
        raise ValueError("lease_id is required")
    ttl = _clamp_ttl(ttl_sec)
    now = time.time()
    path, fd = _with_lock(True)
    try:
        current = _read_unlocked(path)
        if current is None or str(current.get("lease_id") or "") != presented:
            raise PermissionError("GPU session lease is not active")
        current["expires_at"] = now + ttl
        current["refreshed_at"] = now
        _write_unlocked(path, current)
        return dict(current)
    finally:
        _unlock(fd)


def release(lease_id: str) -> bool:
    presented = (lease_id or "").strip()
    if not presented:
        raise ValueError("lease_id is required")
    path, fd = _with_lock(True)
    try:
        current = _read_unlocked(path)
        if current is None:
            return False
        if str(current.get("lease_id") or "") != presented:
            raise PermissionError("GPU session lease does not match")
        _write_unlocked(path, None)
        return True
    finally:
        _unlock(fd)
