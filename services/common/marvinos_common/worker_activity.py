"""Cross-process sticky-worker activity for Files UI live status."""

from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# RAG + vision must not share an Ollama host (CPU/GPU contention).
DEFAULT_EXCLUSIVE_ROLES: frozenset[str] = frozenset({"rag", "vision"})
# Drop abandoned holds so a crashed peer cannot block forever.
DEFAULT_EXCLUSIVE_STALE_SEC = 2100.0


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def worker_key(role: str, endpoint: str, worker_id: int | None = None) -> str:
    base = f"{role}:{endpoint.rstrip('/')}"
    return f"{base}#{worker_id}" if worker_id is not None else base


def _endpoint_lock_name(endpoint: str) -> str:
    safe = (
        endpoint.rstrip("/")
        .replace("://", "_")
        .replace("/", "_")
        .replace(":", "_")
        .replace(".", "_")
    )
    return f"ollama_excl_{safe}.lock"


class EndpointExclusiveLock:
    """Process-held exclusive lock for one Ollama URL (auto-released on crash)."""

    def __init__(self, lock_dir: Path, endpoint: str):
        self.path = Path(lock_dir) / _endpoint_lock_name(endpoint)
        self._fh: Any = None

    def acquire(self, *, blocking: bool = False, shared: bool = False) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self._fh is None:
            self._fh = open(self.path, "a+", encoding="utf-8")
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        flags = mode if blocking else (mode | fcntl.LOCK_NB)
        try:
            fcntl.flock(self._fh.fileno(), flags)
            return True
        except BlockingIOError:
            return False
        except OSError:
            return False

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self._fh.close()
        except OSError:
            pass
        self._fh = None

    def __enter__(self) -> "EndpointExclusiveLock":
        self.acquire(blocking=True)
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class WorkerActivityStore:
    """Atomic JSON map of busy sticky workers (one slot per role+endpoint)."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _empty(self) -> dict[str, Any]:
        return {"updated_at": _utc_now(), "workers": {}}

    def _read_unlocked(self, fh) -> dict[str, Any]:
        try:
            fh.seek(0)
            raw = fh.read()
            if not raw.strip():
                return self._empty()
            data = json.loads(raw)
            if not isinstance(data, dict):
                return self._empty()
            workers = data.get("workers")
            if not isinstance(workers, dict):
                data["workers"] = {}
            return data
        except Exception:
            return self._empty()

    def _write_unlocked(self, fh, data: dict[str, Any]) -> None:
        data = dict(data)
        data["updated_at"] = _utc_now()
        payload = json.dumps(data, indent=2) + "\n"
        fh.seek(0)
        fh.truncate(0)
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())

    def _prune_stale_unlocked(
        self,
        data: dict[str, Any],
        *,
        now: datetime,
        stale_sec: float,
    ) -> bool:
        workers = data.setdefault("workers", {})
        changed = False
        for key, raw in list(workers.items()):
            if not isinstance(raw, dict):
                workers.pop(key, None)
                changed = True
                continue
            started = _parse_iso(str(raw.get("started_at") or ""))
            if started is None:
                continue
            age = (now - started.astimezone(timezone.utc)).total_seconds()
            if age > stale_sec:
                workers.pop(key, None)
                changed = True
        return changed

    def _peer_holder_unlocked(
        self,
        data: dict[str, Any],
        *,
        role: str,
        endpoint: str,
        exclusive_roles: frozenset[str],
    ) -> dict[str, Any] | None:
        if role not in exclusive_roles:
            return None
        endpoint = endpoint.rstrip("/")
        for raw in (data.get("workers") or {}).values():
            if not isinstance(raw, dict):
                continue
            other_role = str(raw.get("role") or "")
            if other_role == role or other_role not in exclusive_roles:
                continue
            if str(raw.get("endpoint") or "").rstrip("/") != endpoint:
                continue
            return raw
        return None

    def _drop_peer_slots_unlocked(
        self,
        data: dict[str, Any],
        *,
        role: str,
        endpoint: str,
        exclusive_roles: frozenset[str],
    ) -> None:
        if role not in exclusive_roles:
            return
        endpoint = endpoint.rstrip("/")
        workers = data.setdefault("workers", {})
        for key, raw in list(workers.items()):
            if not isinstance(raw, dict):
                continue
            other_role = str(raw.get("role") or "")
            if other_role == role or other_role not in exclusive_roles:
                continue
            if str(raw.get("endpoint") or "").rstrip("/") != endpoint:
                continue
            workers.pop(key, None)

    def try_acquire(
        self,
        *,
        role: str,
        endpoint: str,
        path: str,
        worker_id: int | None = None,
        exclusive_roles: Iterable[str] | None = None,
        stale_sec: float = DEFAULT_EXCLUSIVE_STALE_SEC,
        force: bool = False,
    ) -> bool:
        """Mark this role busy on endpoint for the Files UI.

        Real mutual exclusion is ``EndpointExclusiveLock``. When ``force`` is true
        (caller already holds that lock), peer UI slots on the same host are dropped.
        """
        endpoint = (endpoint or "").rstrip("/")
        if not endpoint:
            return False
        roles = frozenset(exclusive_roles or DEFAULT_EXCLUSIVE_ROLES)
        key = worker_key(role, endpoint, worker_id=worker_id)
        now = datetime.now(timezone.utc)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            data = self._read_unlocked(fh)
            changed = self._prune_stale_unlocked(data, now=now, stale_sec=float(stale_sec))
            if not force:
                peer = self._peer_holder_unlocked(
                    data, role=role, endpoint=endpoint, exclusive_roles=roles
                )
                if peer is not None:
                    if changed:
                        self._write_unlocked(fh, data)
                    return False
            else:
                self._drop_peer_slots_unlocked(
                    data, role=role, endpoint=endpoint, exclusive_roles=roles
                )
            data.setdefault("workers", {})[key] = {
                "role": role,
                "endpoint": endpoint,
                "path": path,
                "filename": Path(path).name if path else "",
                "worker_id": worker_id,
                "started_at": _utc_now(),
            }
            self._write_unlocked(fh, data)
            return True

    def set_busy(
        self,
        *,
        role: str,
        endpoint: str,
        path: str,
        worker_id: int | None = None,
    ) -> None:
        """Overwrite this role's busy slot; drop peer exclusive UI slots on the host."""
        endpoint = (endpoint or "").rstrip("/")
        if not endpoint:
            return
        key = worker_key(role, endpoint, worker_id=worker_id)
        roles = DEFAULT_EXCLUSIVE_ROLES
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            data = self._read_unlocked(fh)
            self._drop_peer_slots_unlocked(
                data, role=role, endpoint=endpoint, exclusive_roles=roles
            )
            data.setdefault("workers", {})[key] = {
                "role": role,
                "endpoint": endpoint,
                "path": path,
                "filename": Path(path).name if path else "",
                "worker_id": worker_id,
                "started_at": _utc_now(),
            }
            self._write_unlocked(fh, data)

    def clear(
        self,
        *,
        role: str,
        endpoint: str,
        path: str | None = None,
        worker_id: int | None = None,
    ) -> None:
        endpoint = (endpoint or "").rstrip("/")
        if not endpoint:
            return
        key = worker_key(role, endpoint, worker_id=worker_id)
        if not self.path.exists():
            return
        with self.path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            data = self._read_unlocked(fh)
            workers = data.setdefault("workers", {})
            if worker_id is not None:
                cur = workers.get(key)
                if not cur:
                    return
                if path is not None and cur.get("path") != path:
                    return
                workers.pop(key, None)
            else:
                base = worker_key(role, endpoint)
                removed = False
                for k in list(workers.keys()):
                    if k == base or k.startswith(f"{base}#"):
                        cur = workers.get(k)
                        if path is not None and isinstance(cur, dict) and cur.get("path") != path:
                            continue
                        workers.pop(k, None)
                        removed = True
                if not removed:
                    return
            self._write_unlocked(fh, data)

    def clear_role(self, role: str) -> None:
        """Drop all busy slots for a role (call on indexer startup)."""
        if not self.path.exists():
            return
        with self.path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            data = self._read_unlocked(fh)
            workers = data.setdefault("workers", {})
            drop = [
                k
                for k, raw in workers.items()
                if isinstance(raw, dict) and str(raw.get("role") or "") == role
            ]
            if not drop:
                return
            for k in drop:
                workers.pop(k, None)
            self._write_unlocked(fh, data)

    def snapshot(
        self,
        *,
        endpoints: list[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        if self.path.exists():
            with self.path.open("a+", encoding="utf-8") as fh:
                fcntl.flock(fh, fcntl.LOCK_SH)
                data = self._read_unlocked(fh)
        else:
            data = self._empty()

        workers = data.get("workers") or {}
        by_endpoint: dict[str, list[dict[str, Any]]] = {}
        for _key, raw in workers.items():
            if not isinstance(raw, dict):
                continue
            url = str(raw.get("endpoint") or "").rstrip("/")
            if not url:
                continue
            started = _parse_iso(str(raw.get("started_at") or ""))
            elapsed = (
                max(0.0, (now - started.astimezone(timezone.utc)).total_seconds())
                if started is not None
                else None
            )
            job = {
                "role": str(raw.get("role") or ""),
                "path": str(raw.get("path") or ""),
                "filename": str(raw.get("filename") or Path(str(raw.get("path") or "")).name),
                "worker_id": raw.get("worker_id"),
                "started_at": raw.get("started_at"),
                "elapsed_sec": None if elapsed is None else round(elapsed, 1),
            }
            by_endpoint.setdefault(url, []).append(job)

        ordered_urls: list[str] = []
        seen: set[str] = set()
        for url in endpoints or []:
            u = url.rstrip("/")
            if u and u not in seen:
                seen.add(u)
                ordered_urls.append(u)
        for url in sorted(by_endpoint):
            if url not in seen:
                seen.add(url)
                ordered_urls.append(url)

        rows = []
        for url in ordered_urls:
            jobs = sorted(by_endpoint.get(url, []), key=lambda j: (j.get("role") or "", j.get("path") or ""))
            rows.append(
                {
                    "url": url,
                    "busy": bool(jobs),
                    "jobs": jobs,
                }
            )
        return {
            "updated_at": data.get("updated_at"),
            "endpoints": rows,
        }
