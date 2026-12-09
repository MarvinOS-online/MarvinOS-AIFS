"""Unified lightest-thick-node router for MarvinOS Fleet Groups.

Scores and ranks all candidate thick providers (local if thick + every active thick
member in ``fleet_roster`` / ``peer_links``) using live ``/peer/status`` telemetry
so Ollama, Qdrant/RAG, Whisper, TTS, and SQL workloads always pick the lightest
healthy thick node and automatically fail over if a node goes down.
"""

from __future__ import annotations

import os
import ssl
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from marvinos_common import fleet, fleet_roster, peer_links
from marvinos_common.ollama_client import is_loopback_url

_FAIL_LOCK = threading.Lock()
_FAILED_UNTIL: dict[str, float] = {}
_FAIL_BACKOFF_SEC = float(os.environ.get("MARVINOS_FLEET_FAIL_BACKOFF_SEC", "15"))


@dataclass(frozen=True)
class TargetEndpoint:
    service: str
    url: str
    gateway_base: str
    headers: dict[str, str]
    verify_tls: bool | str | ssl.SSLContext
    node_id: str
    name: str
    score: float
    is_local: bool


def mark_failed(url: str, *, backoff_sec: float | None = None) -> None:
    """Temporarily deprioritize a failing endpoint so callers immediately fail over."""
    key = (url or "").strip().rstrip("/")
    if not key:
        return
    ttl = _FAIL_BACKOFF_SEC if backoff_sec is None else max(1.0, float(backoff_sec))
    with _FAIL_LOCK:
        _FAILED_UNTIL[key] = time.monotonic() + ttl


def mark_healthy(url: str) -> None:
    key = (url or "").strip().rstrip("/")
    if not key:
        return
    with _FAIL_LOCK:
        _FAILED_UNTIL.pop(key, None)


def is_in_backoff(url: str) -> bool:
    key = (url or "").strip().rstrip("/")
    if not key:
        return False
    now = time.monotonic()
    with _FAIL_LOCK:
        until = _FAILED_UNTIL.get(key)
        if until is None:
            return False
        if now >= until:
            _FAILED_UNTIL.pop(key, None)
            return False
        return True


def _is_thin_host() -> bool:
    return (os.environ.get("MARVINOS_MODE") or "full").strip().lower() == "thin"


def _candidate_gateways() -> list[dict[str, str]]:
    """All remote thick gateways (active fleet members first, then explicit links)."""
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for link in peer_links.load_links():
        if not link.get("enabled", True):
            continue
        base = str(link.get("url") or "").strip().rstrip("/")
        tok = str(link.get("token") or "").strip()
        if not base or base in seen:
            continue
        seen.add(base)
        out.append(
            {
                "gateway_base": base,
                "token": tok,
                "node_id": str(link.get("peer_id") or ""),
                "name": str(link.get("name") or urlparse(base).hostname or base),
            }
        )
    return out


def _peer_status_for_gateway(gateway_base: str) -> dict[str, Any] | None:
    return fleet.fetch_peer_status(f"{gateway_base}/peer/ollama")


def _cpu_ram_penalty(status: dict[str, Any]) -> float:
    """Negative penalty for busy CPU / scarce RAM (higher = lighter host)."""
    score = 0.0
    cores = max(1.0, float(status.get("cpu_cores") or 1.0))
    load1 = float(status.get("cpu_load_1m") or 0.0)
    # Normalized CPU load: 0.0 -> 0 penalty; 1.0 (100% saturated) -> -15
    score -= min(30.0, (load1 / cores) * 15.0)
    ram_mb = float(status.get("ram_avail_mb") or 0.0)
    if ram_mb > 0:
        # +1 per 4 GiB available RAM, capped at +8
        score += min(8.0, ram_mb / 4096.0)
    return score


def _gpu_headroom_score(status: dict[str, Any]) -> float:
    score = 0.0
    for gpu in status.get("gpus") or []:
        if not isinstance(gpu, dict):
            continue
        mem_free = float(gpu.get("mem_free_mib") or 0.0)
        util = float(gpu.get("util_percent") or 0.0)
        score += min(15.0, mem_free / 1024.0)
        score -= util / 20.0
    return score


def _score_peer_for_service(
    service: str,
    gateway_base: str,
    *,
    role: str = "text",
    want_model: str | None = None,
    collection: str | None = None,
    target_host_id: str | None = None,
) -> float:
    service_url = f"{gateway_base}/peer/{service}"
    if service == "sql":
        service_url = f"{gateway_base}/peer"

    penalty = -1000.0 if is_in_backoff(service_url) or is_in_backoff(gateway_base) else 0.0

    if service == "ollama":
        return penalty + fleet.score_endpoint(
            service_url, role=role, want_model=want_model
        )

    status = _peer_status_for_gateway(gateway_base)
    if status is None:
        return penalty - 500.0

    score = 20.0 + penalty + _cpu_ram_penalty(status)

    if service == "qdrant":
        if status.get("qdrant_ok") is False:
            return score - 500.0
        lat = status.get("qdrant_latency_ms")
        if lat is not None:
            score -= min(25.0, float(lat) / 20.0)
        # Prefer nodes with fresher replica watermark when available
        replicas = status.get("replicas") or {}
        if target_host_id and isinstance(replicas.get(target_host_id), dict):
            rag_seq = int(replicas[target_host_id].get("rag_seq") or 0)
            score += min(15.0, rag_seq / 1000.0)
    elif service == "whisper":
        inflight = int(status.get("whisper_in_flight") or 0)
        score -= inflight * 40.0
        score += _gpu_headroom_score(status)
    elif service == "tts":
        inflight = int(status.get("tts_in_flight") or 0)
        score -= inflight * 40.0
    elif service == "sql":
        replicas = status.get("replicas") or {}
        if target_host_id and isinstance(replicas.get(target_host_id), dict):
            sql_seq = int(replicas[target_host_id].get("sql_seq") or 0)
            score += min(15.0, sql_seq / 1000.0)

    # Stable tie-breaker by hostname
    host = (urlparse(gateway_base).hostname or gateway_base).lower()
    score -= (sum(ord(c) for c in host) % 7) * 0.01
    return score


def _auth_headers_for(service: str, token: str, api_key: str = "") -> dict[str, str]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        if service == "qdrant":
            headers["api-key"] = token
    elif api_key and service == "qdrant":
        headers["api-key"] = api_key
    return headers


def rank_endpoints(
    service: str,
    *,
    local_url: str | None = None,
    local_api_key: str = "",
    role: str = "text",
    want_model: str | None = None,
    collection: str | None = None,
    target_host_id: str | None = None,
    prefer_local_bonus: float = 25.0,
) -> list[TargetEndpoint]:
    """Return candidate endpoints for ``service`` sorted lightest-first."""
    svc = service.strip().lower()
    candidates: list[TargetEndpoint] = []
    seen_urls: set[str] = set()

    # 1. Local thick service (only when running as thick/full or loopback URL provided)
    loc = (local_url or "").strip().rstrip("/")
    if loc:
        is_loc_loopback = is_loopback_url(loc)
        if is_loc_loopback and not _is_thin_host():
            backoff_pen = -1000.0 if is_in_backoff(loc) else 0.0
            local_score = 20.0 + prefer_local_bonus + backoff_pen
            candidates.append(
                TargetEndpoint(
                    service=svc,
                    url=loc,
                    gateway_base="",
                    headers=_auth_headers_for(svc, "", api_key=local_api_key),
                    verify_tls=True,
                    node_id=fleet_roster.my_node_id() or "local",
                    name="local",
                    score=local_score,
                    is_local=True,
                )
            )
            seen_urls.add(loc)

    # 2. All active remote thick gateways in the Fleet Group / peer_links
    for gw in _candidate_gateways():
        base = gw["gateway_base"]
        ep_url = f"{base}/peer/{svc}" if svc != "sql" else f"{base}/peer"
        if ep_url in seen_urls:
            continue
        seen_urls.add(ep_url)
        sc = _score_peer_for_service(
            svc,
            base,
            role=role,
            want_model=want_model,
            collection=collection,
            target_host_id=target_host_id,
        )
        candidates.append(
            TargetEndpoint(
                service=svc,
                url=ep_url,
                gateway_base=base,
                headers=_auth_headers_for(svc, gw["token"]),
                verify_tls=fleet_roster.peer_ssl_verify(base),
                node_id=gw["node_id"],
                name=gw["name"],
                score=sc,
                is_local=False,
            )
        )

    # 3. Fallback to configured non-loopback local_url (e.g., thin client peer.env) if not already listed
    if loc and loc not in seen_urls:
        tok = peer_links.token_for_url(loc)
        if not tok:
            try:
                from marvinos_common import secrets_store

                tok = secrets_store.resolve_token(
                    inline=os.environ.get("MARVINOS_PEER_TOKEN"),
                    token_file=os.environ.get("MARVINOS_PEER_TOKEN_FILE"),
                    secret_name="peer-primary.token",
                )
            except Exception:
                tok = os.environ.get("MARVINOS_PEER_TOKEN", "").strip()
        gw_base = peer_links.gateway_base(loc) if "/peer/" in loc else ""
        sc = (
            _score_peer_for_service(
                svc, gw_base, role=role, want_model=want_model, collection=collection
            )
            if gw_base
            else (10.0 + (-1000.0 if is_in_backoff(loc) else 0.0))
        )
        candidates.append(
            TargetEndpoint(
                service=svc,
                url=loc,
                gateway_base=gw_base,
                headers=_auth_headers_for(svc, tok, api_key=local_api_key),
                verify_tls=(
                    fleet_roster.peer_ssl_verify(gw_base or loc)
                    if loc.lower().startswith("https://")
                    else True
                ),
                node_id="configured",
                name=urlparse(loc).hostname or "configured",
                score=sc,
                is_local=is_loopback_url(loc),
            )
        )

    candidates.sort(key=lambda c: (-c.score, c.name))
    return candidates


def pick_best(service: str, **kwargs: Any) -> TargetEndpoint | None:
    ranked = rank_endpoints(service, **kwargs)
    return ranked[0] if ranked else None
