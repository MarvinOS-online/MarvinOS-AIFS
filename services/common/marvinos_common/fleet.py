"""Fleet-aware Ollama endpoint scoring for MarvinOS sticky workers.

Prefers hosts that:
  1. Still have fair-share capacity for this peer (provider /peer/status)
  2. Already have the target model hot in VRAM (/api/ps or peer loaded_models)
  3. Have spare GPU memory / lower utilization
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from marvinos_common.ollama_client import is_loopback_url, normalize_ollama_url

_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, tuple[float, dict[str, Any], float]] = {}
_CACHE_TTL_SEC = float(os.environ.get("MARVINOS_FLEET_STATUS_TTL", "15"))
_FAIL_TTL_SEC = float(os.environ.get("MARVINOS_FLEET_STATUS_FAIL_TTL", "20"))
_RANK_TIMEOUT_SEC = float(os.environ.get("MARVINOS_FLEET_RANK_TIMEOUT", "0.6"))
_UNAVAILABLE = {"_marvinos_unavailable": True}


def peer_gateway_base(ollama_url: str) -> str | None:
    """Return https://host:8443 for a .../peer/ollama URL, else None."""
    url = normalize_ollama_url(ollama_url)
    if "/peer/ollama" not in url:
        return None
    return url.split("/peer/ollama", 1)[0].rstrip("/")


def is_peer_ollama_url(url: str) -> bool:
    return peer_gateway_base(url) is not None


def _auth_headers(url: str = "") -> dict[str, str]:
    """Bearer for the Fleet Group gateway that ``url`` belongs to."""
    from marvinos_common.peer_links import token_for_url

    token = token_for_url(url) if url else ""
    if not token:
        try:
            from marvinos_common import fleet_roster

            token = fleet_roster.my_fleet_token()
        except Exception:
            token = ""
    if not token:
        return {}
    return {"Authorization": f"Bearer {token}"}


def _get_cached(key: str) -> dict[str, Any] | None:
    now = time.time()
    with _CACHE_LOCK:
        hit = _STATUS_CACHE.get(key)
        if not hit:
            return None
        ts, data, ttl = hit
        if now - ts > ttl:
            return None
        return data


def _put_cached(key: str, data: dict[str, Any], *, ttl: float | None = None) -> None:
    with _CACHE_LOCK:
        _STATUS_CACHE[key] = (time.time(), data, _CACHE_TTL_SEC if ttl is None else float(ttl))


def rank_timeout() -> float:
    return max(0.2, float(_RANK_TIMEOUT_SEC))


def fetch_peer_status(ollama_url: str, *, timeout: float = 3.0) -> dict[str, Any] | None:
    base = peer_gateway_base(ollama_url)
    if not base:
        return None
    cached = _get_cached(f"peer:{base}")
    if cached is not None:
        if cached.get("_marvinos_unavailable"):
            return None
        return cached
    from marvinos_common import fleet_roster

    try:
        with httpx.Client(timeout=timeout, verify=fleet_roster.peer_ssl_verify(base)) as client:
            resp = client.get(f"{base}/peer/status", headers=_auth_headers(base))
            if resp.status_code != 200:
                _put_cached(f"peer:{base}", dict(_UNAVAILABLE), ttl=_FAIL_TTL_SEC)
                return None
            data = resp.json()
            if isinstance(data, dict):
                _put_cached(f"peer:{base}", data)
                return data
    except Exception:
        _put_cached(f"peer:{base}", dict(_UNAVAILABLE), ttl=_FAIL_TTL_SEC)
        return None
    _put_cached(f"peer:{base}", dict(_UNAVAILABLE), ttl=_FAIL_TTL_SEC)
    return None


def prefetch_peer_statuses(urls: list[str], *, timeout: float | None = None) -> None:
    """Warm the peer-status cache in parallel so ranking does not probe serially."""
    timeout = rank_timeout() if timeout is None else float(timeout)
    pending: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        url = normalize_ollama_url(raw)
        base = peer_gateway_base(url) if url else None
        if not base or base in seen:
            continue
        seen.add(base)
        if _get_cached(f"peer:{base}") is None:
            pending.append(url if "/peer/ollama" in url else f"{base}/peer/ollama")
    if not pending:
        return
    workers = min(8, len(pending))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda item: fetch_peer_status(item, timeout=timeout), pending))


def fetch_local_ps(ollama_url: str, *, timeout: float = 2.0) -> list[dict[str, Any]]:
    url = normalize_ollama_url(ollama_url)
    if not url or is_peer_ollama_url(url):
        return []
    cached = _get_cached(f"ps:{url}")
    if cached is not None:
        return list(cached.get("models") or [])
    try:
        with httpx.Client(timeout=timeout, verify=is_loopback_url(url)) as client:
            resp = client.get(f"{url}/api/ps")
            if resp.status_code != 200:
                return []
            models = list((resp.json() or {}).get("models") or [])
            _put_cached(f"ps:{url}", {"models": models})
            return models
    except Exception:
        return []


def _model_names(models: list[dict[str, Any]]) -> set[str]:
    names: set[str] = set()
    for item in models:
        if not isinstance(item, dict):
            continue
        for key in ("name", "model"):
            val = str(item.get(key) or "").strip().lower()
            if val:
                names.add(val)
                names.add(val.split(":", 1)[0])
    return names


def endpoint_can_accept_batch(ollama_url: str, role: str) -> bool:
    """Soft gate for sticky workers before claiming a batch GPU job."""
    from marvinos_common import gpu_park

    if is_loopback_url(ollama_url) and gpu_park.parked_for(ollama_url) is not None:
        return False
    status = fetch_peer_status(ollama_url)
    if status is None:
        # Local / non-peer endpoints: exclusive locks handle concurrency.
        return True
    if status.get("gpu_parked"):
        return False
    limits = ((status.get("caller") or {}).get("limits") or {}).get(role) or {}
    if "can_accept_batch" in limits:
        return bool(limits["can_accept_batch"])
    # Fallback: spare global slots for the role.
    role_info = ((status.get("fair_share") or {}).get("roles") or {}).get(role) or {}
    return int(role_info.get("slots_free") or 0) > 0


def score_endpoint(
    ollama_url: str,
    *,
    role: str = "text",
    want_model: str | None = None,
) -> float:
    """Higher is better. Used to order sticky workers / prefer hot models."""
    url = normalize_ollama_url(ollama_url)
    if not url:
        return -1e9

    score = 0.0
    # Prefer loopback slightly so a healthy local GPU stays primary when equal.
    if is_loopback_url(url):
        score += 5.0

    status = fetch_peer_status(url, timeout=rank_timeout())
    loaded: list[dict[str, Any]] = []
    if status is not None and (status.get("gpu_parked") or status.get("gpu_busy")):
        score -= 200.0
    if status is not None:
        caller_limits = ((status.get("caller") or {}).get("limits") or {}).get(role) or {}
        if caller_limits.get("can_accept_batch") is False:
            score -= 100.0
        else:
            score += 20.0
            free = int(caller_limits.get("slots_free_global") or 0)
            score += min(10.0, free * 2.0)
            inflight = int(caller_limits.get("in_flight") or 0)
            fair = max(1, int(caller_limits.get("fair_share") or 1))
            score += max(0.0, (fair - inflight) * 3.0)

        for gpu in status.get("gpus") or []:
            if not isinstance(gpu, dict):
                continue
            mem_free = float(gpu.get("mem_free_mib") or 0.0)
            util = float(gpu.get("util_percent") or 0.0)
            score += min(15.0, mem_free / 1024.0)  # +1 per free GiB, capped
            score -= util / 20.0

        loaded = list(status.get("loaded_models") or [])
    else:
        loaded = fetch_local_ps(url)

    if want_model:
        want = want_model.strip().lower()
        names = _model_names(loaded)
        if want in names or want.split(":", 1)[0] in names:
            score += 40.0  # hot model wins over cold peers
        elif loaded:
            score -= 5.0  # something else is resident — mild penalty

    # Stable tie-break by host so ordering doesn't thrash.
    try:
        host = (urlparse(url).hostname or url).lower()
    except Exception:
        host = url.lower()
    score -= (sum(ord(c) for c in host) % 7) * 0.01
    return score


def rag_concurrency_for_endpoint(ollama_url: str, *, default: int | None = None) -> int:
    """Return optimal RAG embedding concurrency (1..10) benchmarked for ``ollama_url``."""
    env_fallback = default
    if env_fallback is None:
        try:
            env_fallback = int(os.environ.get("MARVINOS_RAG_CONCURRENCY_PER_GPU", "4"))
        except ValueError:
            env_fallback = 4
    fallback = max(1, min(10, int(env_fallback)))

    url = normalize_ollama_url(ollama_url)
    if not url:
        return fallback

    if is_loopback_url(url):
        bench_path = Path(
            os.environ.get("MARVINOS_RAG_BENCH_JSON", "/etc/marvinos/rag-concurrency.json")
        )
        try:
            if bench_path.is_file():
                data = json.loads(bench_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    gpus = data.get("gpus") if isinstance(data.get("gpus"), dict) else {}
                    entry = gpus.get(url)
                    if isinstance(entry, dict) and int(entry.get("best_parallel") or 0) >= 1:
                        return max(1, min(10, int(entry["best_parallel"])))
                    if int(data.get("primary_best_parallel") or 0) >= 1:
                        return max(1, min(10, int(data["primary_best_parallel"])))
        except Exception:
            pass
        return fallback

    status = fetch_peer_status(url)
    if isinstance(status, dict):
        try:
            val = int(status.get("rag_concurrency") or 0)
            if val >= 1:
                return max(1, min(10, val))
        except (TypeError, ValueError):
            pass
    return fallback


def rank_ollama_urls(
    urls: list[str],
    *,
    role: str = "text",
    want_model: str | None = None,
) -> list[str]:
    prefetch_peer_statuses(urls)
    scored = [
        (score_endpoint(u, role=role, want_model=want_model), idx, u)
        for idx, u in enumerate(urls)
    ]
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [u for _, _, u in scored]
