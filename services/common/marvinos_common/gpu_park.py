"""Local Ollama endpoints set aside while deep thinking keeps its model loaded.

While an endpoint is parked, interactive Ollama calls for it go to a fleet
peer. The holder refreshes the record; an abandoned record expires.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

TTL_SEC = 240.0


def park_path() -> Path:
    override = (os.environ.get("MARVINOS_GPU_PARK_PATH") or "").strip()
    if override:
        return Path(override)
    from marvinos_common.gpu_session import session_path

    return session_path().with_name("gpu-park.json")


def _release_path() -> Path:
    path = park_path()
    return path.with_name(path.name + ".release")


def read() -> dict[str, Any] | None:
    try:
        data = json.loads(park_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        if float(data.get("expires_at") or 0) <= time.time():
            return None
    except (TypeError, ValueError):
        return None
    return data


def write(state: dict[str, Any]) -> None:
    path = park_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {**state, "expires_at": time.time() + TTL_SEC}
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)
    release = _release_path()
    if not release.exists():
        release.touch()
        os.chmod(release, 0o666)


def clear() -> None:
    for path in (park_path(), _release_path()):
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _key(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


def parked_for(url: str) -> dict[str, Any] | None:
    state = read()
    if state is None:
        return None
    key = _key(url)
    return state if any(_key(e) == key for e in state.get("endpoints") or []) else None


def request_release(reason: str) -> None:
    try:
        _release_path().write_text((reason or "release")[:200], encoding="utf-8")
    except OSError:
        pass


def release_requested() -> str:
    try:
        return _release_path().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def has_model(names: list[str] | set[str], model: str) -> bool:
    if not model:
        return True
    return model in names or f"{model}:latest" in names or model.removesuffix(":latest") in names


def offload_targets(state: dict[str, Any], model: str) -> list[str]:
    """Peers that can serve ``model``, least loaded first."""
    rows = [p for p in state.get("peers") or [] if isinstance(p, dict) and p.get("url")]
    rows = [p for p in rows if has_model(list(p.get("models") or []), model)]
    rows.sort(key=lambda p: float(p.get("load") or 0.0))
    return [str(p["url"]) for p in rows]


def wait_cleared(url: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while parked_for(url) is not None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True
