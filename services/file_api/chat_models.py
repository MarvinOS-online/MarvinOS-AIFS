"""Ollama models a Chat conversation may answer with."""

from __future__ import annotations

import re
import threading
import time
from typing import Any

import httpx

_SPECIAL_RE = re.compile(
    r"embed|rerank|minilm|(?:^|[-_/:.])bge(?:[-_.:]|$)|(?:^|[-_/])e5(?:[-_.:]|$)|"
    r"(?:^|[-_/.]|\d)vl(?:[-_.:]|\d|$)|vision|llava|moondream|minicpm-v|ocr|"
    r"whisper|tts|guard|reward|clip",
    re.IGNORECASE,
)
_EMBED_FAMILIES = {"bert", "nomic-bert", "xlm-roberta", "jina-bert-v2"}
_TTL = 60.0
_lock = threading.Lock()
_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
_caps: dict[str, list[str]] = {}


def is_chat_model(name: str, *, roles: dict[str, str], family: str = "", capabilities: list[str] | None = None) -> bool:
    if not name:
        return False
    if name == roles.get("chat"):
        return True
    for role in ("rag", "ranking", "summary", "vision"):
        if name == roles.get(role):
            return False
    if _SPECIAL_RE.search(name) or family.lower() in _EMBED_FAMILIES:
        return False
    if capabilities:
        if "embedding" in capabilities or "completion" not in capabilities:
            return False
    return True


def _capabilities(client: httpx.Client, url: str, name: str) -> list[str]:
    if name in _caps:
        return _caps[name]
    try:
        resp = client.post(f"{url}/api/show", json={"model": name})
        caps = [str(c) for c in (resp.json().get("capabilities") or [])] if resp.status_code == 200 else []
    except Exception:
        return []
    _caps[name] = caps
    return caps


def chat_models() -> tuple[list[dict[str, Any]], str]:
    """Installed general chat models and the default Chat model."""
    global _cache
    from marvinos_common.config import get_settings
    from marvinos_common.model_roles import current_role_models
    from marvinos_common.ollama_client import OllamaClient

    roles = current_role_models()
    default = roles.get("chat") or ""
    with _lock:
        stamp, rows = _cache
        if rows and rows[0]["name"] == default and time.monotonic() - stamp < _TTL:
            return rows, default
    settings = get_settings()
    found: dict[str, dict[str, Any]] = {}
    for url in settings.resolved_ollama_urls(role="text", rank=False):
        try:
            ollama = OllamaClient(url, timeout=4.0, role="text", priority="interactive")
            base = ollama.base_url.rstrip("/")
            with ollama._http() as client:
                resp = client.get(f"{base}/api/tags")
                items = ((resp.json() or {}).get("models") or []) if resp.status_code == 200 else []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("name") or item.get("model") or "").strip()
                    if not name or name in found:
                        continue
                    details = item.get("details") if isinstance(item.get("details"), dict) else {}
                    family = str(details.get("family") or "")
                    if not is_chat_model(name, roles=roles, family=family):
                        continue
                    caps = _capabilities(client, base, name)
                    if not is_chat_model(name, roles=roles, family=family, capabilities=caps):
                        continue
                    found[name] = {"name": name, "label": name, "size": int(item.get("size") or 0)}
        except Exception:
            continue
    if default and default not in found:
        found[default] = {"name": default, "label": default, "size": 0}
    rows = sorted(found.values(), key=lambda r: (r["name"] != default, r["name"].lower()))
    with _lock:
        _cache = (time.monotonic(), rows)
    return rows, default
