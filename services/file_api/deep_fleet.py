"""Fleet awareness for deep thinking: peer load, offload, and remote runs."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from marvinos_common import gpu_park

log = logging.getLogger("marvinos.deep_fleet")

MAX_LOAD = float(os.environ.get("MARVINOS_DEEP_THINKING_PEER_MAX_LOAD") or 0.75)
HOLD_MAX_LOAD = 0.95
_CACHE_TTL = 15.0
_lock = threading.Lock()
_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
_tags: dict[str, tuple[float, list[str]]] = {}


def enabled() -> bool:
    return (os.environ.get("MARVINOS_DEEP_THINKING_FLEET") or "1").strip().lower() not in {"0", "false", "no", "off"}


def _links() -> list[dict[str, Any]]:
    if not enabled():
        return []
    try:
        from marvinos_common import fleet_roster, peer_links

        if not fleet_roster.is_fleet_member():
            return []
        return [dict(link) for link in peer_links.enabled_gpu_links() if link.get("url")]
    except Exception:
        return []


def _client(base: str, timeout: Any) -> httpx.Client:
    from marvinos_common import fleet, fleet_roster

    return httpx.Client(timeout=timeout, verify=fleet_roster.peer_ssl_verify(base), headers=fleet._auth_headers(base))


def peer_load(status: dict[str, Any]) -> float:
    """0 is idle and 1 is fully busy."""
    gpus = [g for g in status.get("gpus") or [] if isinstance(g, dict)]
    util = max((float(g.get("util_percent") or 0) for g in gpus), default=0.0) / 100.0
    roles = (status.get("fair_share") or {}).get("roles") or {}
    slots = 0.0
    for role in ("text", "rag"):
        info = roles.get(role) or {}
        total = int(info.get("slots_total") or 0)
        if total:
            slots = max(slots, int(info.get("slots_used") or 0) / total)
    cores = float(status.get("cpu_cores") or 1) or 1.0
    cpu = min(1.0, float(status.get("cpu_load_1m") or 0) / cores)
    return round(min(1.0, max(util, slots, cpu * 0.8)), 3)


def _ollama_models(client: httpx.Client, base: str) -> list[str]:
    hit = _tags.get(base)
    if hit and time.monotonic() - hit[0] < 120:
        return hit[1]
    resp = client.get(f"{base}/peer/ollama/api/tags")
    resp.raise_for_status()
    names = [str(m.get("name") or m.get("model")) for m in resp.json().get("models") or [] if isinstance(m, dict)]
    _tags[base] = (time.monotonic(), names)
    return names


def _probe(link: dict[str, Any]) -> dict[str, Any] | None:
    base = str(link["url"]).rstrip("/")
    try:
        with _client(base, httpx.Timeout(4.0, connect=2.0)) as client:
            resp = client.get(f"{base}/peer/status")
            if resp.status_code != 200:
                return None
            status = resp.json()
            # GPU use spikes while a request runs; keep the quietest of a few samples.
            for _ in range(2):
                if peer_load(status) <= MAX_LOAD:
                    break
                time.sleep(0.5)
                again = client.get(f"{base}/peer/status")
                if again.status_code == 200 and peer_load(again.json()) < peer_load(status):
                    status = again.json()
            models = _ollama_models(client, base)
            deep: dict[str, Any] = {}
            try:
                got = client.get(f"{base}/peer/deep-thinking")
                if got.status_code == 200 and isinstance(got.json(), dict):
                    deep = got.json()
            except Exception:
                deep = {}
    except Exception:
        return None
    gpus = [g for g in status.get("gpus") or [] if isinstance(g, dict)]
    if not gpus:
        return None
    text = ((status.get("fair_share") or {}).get("roles") or {}).get("text") or {}
    return {
        "base": base,
        "url": f"{base}/peer/ollama",
        "name": str(link.get("name") or status.get("hostname") or base),
        "load": peer_load(status),
        "models": models,
        "busy": bool(status.get("gpu_busy") or status.get("gpu_benchmark_active")),
        "parked": bool(status.get("gpu_parked")),
        "text_free": int(text.get("slots_free", 1) or 0) > 0,
        "vram_mib": max(float(g.get("mem_total_mib") or 0) for g in gpus),
        "deep_models": [m for m in deep.get("models") or [] if isinstance(m, dict) and m.get("id")],
        "deep_busy": bool(deep.get("busy")),
        "deep_warm": str(deep.get("warm") or ""),
    }


def peers(*, fresh: bool = False) -> list[dict[str, Any]]:
    global _cache
    links = _links()
    if not links:
        return []
    with _lock:
        stamp, rows = _cache
        if not fresh and stamp and time.monotonic() - stamp < _CACHE_TTL:
            return rows
    with ThreadPoolExecutor(max_workers=min(8, len(links))) as pool:
        found = [row for row in pool.map(_probe, links) if row is not None]
    found.sort(key=lambda r: r["load"])
    with _lock:
        _cache = (time.monotonic(), found)
    return found


def forget() -> None:
    global _cache
    with _lock:
        _cache = (0.0, [])


def offload_plan(rows: list[dict[str, Any]], *, holding: bool = False) -> list[dict[str, Any]]:
    """Peers that together can take over this host's normal Ollama work."""
    from marvinos_common.model_roles import current_role_models

    limit = HOLD_MAX_LOAD if holding else MAX_LOAD
    usable = [
        r for r in rows
        if not r["parked"] and not r["busy"] and r["load"] <= limit and (holding or r["text_free"])
    ]
    if not usable:
        return []
    roles = current_role_models()
    for role in ("chat", "ranking", "rag"):
        model = roles.get(role) or ""
        if model and not any(gpu_park.has_model(r["models"], model) for r in usable):
            return []
    return [{"url": r["url"], "name": r["name"], "load": r["load"], "models": r["models"]} for r in usable]


def remote_models(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for peer in rows:
        for model in peer["deep_models"]:
            out.setdefault(str(model["id"]), {**model, "peer": peer["name"]})
    return list(out.values())


def candidates(rows: list[dict[str, Any]], model_id: str) -> list[dict[str, Any]]:
    out = []
    for peer in rows:
        if peer["deep_busy"] or peer["busy"]:
            continue
        match = next((m for m in peer["deep_models"] if model_id in {m.get("id"), m.get("name")}), None)
        if match is None or match.get("fits") is False:
            continue
        warm = peer["deep_warm"] == match.get("id")
        if not warm and peer["load"] > MAX_LOAD:
            continue
        out.append({**peer, "deep_id": str(match["id"]), "warm": warm})
    out.sort(key=lambda p: (not p["warm"], p["load"]))
    return out


def run_remote(
    peer: dict[str, Any],
    messages: list[dict[str, str]],
    effort: str,
    status: Callable[[str], None],
) -> dict[str, Any]:
    from deep_thinking import DeepThinkingError

    body = {"model": peer["deep_id"], "messages": messages, "reasoning_effort": effort}
    started = False
    try:
        with _client(peer["base"], httpx.Timeout(120.0, connect=5.0)) as client:
            with client.stream("POST", f"{peer['base']}/peer/deep-thinking/run", json=body) as resp:
                if resp.status_code != 200:
                    resp.read()
                    raise RemoteUnavailable(f"{peer['name']} refused deep thinking ({resp.status_code})")
                for line in resp.iter_lines():
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    kind = event.get("type")
                    if kind == "status":
                        started = True
                        if not event.get("keepalive"):
                            status(f"{event.get('label') or ''} ({peer['name']})")
                    elif kind == "result":
                        data = dict(event.get("data") or {})
                        data["host"] = peer["name"]
                        return data
                    elif kind == "error":
                        code = int(event.get("status") or 502)
                        detail = str(event.get("detail") or "Deep thinking failed")
                        if not started or code in {429, 503}:
                            raise RemoteUnavailable(detail)
                        raise DeepThinkingError(code, f"{peer['name']}: {detail}",
                                                restored=bool(event.get("restored", True)), model=peer["deep_id"])
    except (httpx.HTTPError, ValueError) as exc:
        if not started:
            raise RemoteUnavailable(str(exc)) from exc
        raise DeepThinkingError(502, f"Lost contact with {peer['name']}: {exc}", model=peer["deep_id"]) from exc
    if not started:
        raise RemoteUnavailable(f"{peer['name']} did not answer")
    raise DeepThinkingError(502, f"{peer['name']} ended deep thinking without an answer", model=peer["deep_id"])


class RemoteUnavailable(Exception):
    pass
