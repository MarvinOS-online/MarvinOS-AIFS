"""MarvinOS Peer Gateway — authenticated HTTPS proxy with fair-share GPU admission.

Fleet Group members authenticate with a revocable host bearer token and get:
  - /peer/status      -> GPU load, loaded models, slot/fair-share view
  - /peer/ollama/*    -> local Ollama (admission-controlled for generate/chat/embed)
  - /peer/qdrant/*    -> local Qdrant, restricted to the peer's collection
  - /peer/whisper/*   -> local Whisper
  - /peer/tts/*       -> local TTS

Fair-share rules (provider-enforced):
  - Each role has a fixed slot pool (vision/rag/text).
  - Active peers share those slots: peer_limit = max(1, floor(slots / active_peers)).
  - One burst slot may be borrowed only when spare capacity exists.
  - Interactive (Ask/Chat) requests may use remaining global slots even if a peer
    is at its batch fair-share, so indexing cannot starve humans.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

_COMMON_ROOT = Path(__file__).resolve().parents[1] / "common"
if _COMMON_ROOT.is_dir() and str(_COMMON_ROOT) not in sys.path:
    sys.path.insert(0, str(_COMMON_ROOT))

from marvinos_common import fleet_roster  # noqa: E402
from marvinos_common import fleet_sync_state  # noqa: E402
from marvinos_common import gpu_bench  # noqa: E402
from marvinos_common import gpu_park  # noqa: E402
from marvinos_common import gpu_session  # noqa: E402
from marvinos_common.db import FSIRepository  # noqa: E402
from marvinos_common.local_auth import (  # noqa: E402
    TOKEN_HEADER,
    load_local_api_token,
    token_matches,
)
from marvinos_common.access import path_is_foreign_home  # noqa: E402
from marvinos_common.peercred import file_api_sock_path  # noqa: E402

PEERS_FILE = Path(os.environ.get("MARVINOS_PEERS_FILE", "/etc/marvinos/peers.json"))
TLS_CERT_FILE = Path(os.environ.get("MARVINOS_PEER_TLS_CERT", "/etc/marvinos/peer-tls/cert.pem"))
TLS_KEY_FILE = Path(os.environ.get("MARVINOS_PEER_TLS_KEY", "/etc/marvinos/peer-tls/key.pem"))
PEER_PORT = int(os.environ.get("MARVINOS_PEER_PORT", "8443"))
PEER_BIND = os.environ.get("MARVINOS_PEER_BIND", "0.0.0.0")

LOCAL_OLLAMA = os.environ.get("MARVINOS_LOCAL_OLLAMA", "http://127.0.0.1:11434").rstrip("/")
LOCAL_QDRANT = os.environ.get("MARVINOS_LOCAL_QDRANT", "http://127.0.0.1:6333").rstrip("/")
LOCAL_WHISPER = os.environ.get("MARVINOS_LOCAL_WHISPER", "http://127.0.0.1:9000").rstrip("/")
LOCAL_TTS = os.environ.get("MARVINOS_LOCAL_TTS", "http://127.0.0.1:8000").rstrip("/")
def _resolve_local_qdrant_key() -> str:
    try:
        from marvinos_common import secrets_store

        return secrets_store.resolve_qdrant_api_key(
            inline=os.environ.get("QDRANT_API_KEY"),
            key_file=os.environ.get("QDRANT_API_KEY_FILE"),
        )
    except Exception:
        return (os.environ.get("QDRANT_API_KEY") or "").strip()


LOCAL_QDRANT_KEY = _resolve_local_qdrant_key()
LOCAL_QDRANT_COLLECTION = os.environ.get("QDRANT_COLLECTION", "marvinos_files").strip() or "marvinos_files"
LOCAL_FSI_DB = Path(os.environ.get("FSI_DB_PATH", "/var/lib/marvinos/indexer/fsi.db"))
LOCAL_EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "qwen3-embedding:0.6b").strip()

# Role slot pools — sized for typical single/multi-GPU providers; override via env.
RAG_BENCH_FILE = Path(os.environ.get("MARVINOS_RAG_BENCH_JSON", "/etc/marvinos/rag-concurrency.json"))


def _local_rag_concurrency() -> int:
    try:
        if RAG_BENCH_FILE.is_file():
            data = json.loads(RAG_BENCH_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                gpus = data.get("gpus") if isinstance(data.get("gpus"), dict) else {}
                entry = gpus.get(LOCAL_OLLAMA)
                if isinstance(entry, dict) and int(entry.get("best_parallel") or 0) >= 1:
                    return max(1, min(10, int(entry["best_parallel"])))
                if int(data.get("primary_best_parallel") or 0) >= 1:
                    return max(1, min(10, int(data["primary_best_parallel"])))
    except Exception:
        pass
    try:
        return max(1, min(10, int(os.environ.get("MARVINOS_RAG_CONCURRENCY_PER_GPU", "4"))))
    except ValueError:
        return 4


SLOT_LIMITS = {
    "vision": int(os.environ.get("MARVINOS_PEER_SLOTS_VISION", "2")),
    "rag": max(
        int(os.environ.get("MARVINOS_PEER_SLOTS_RAG", "8")),
        _local_rag_concurrency() * 2,
    ),
    "text": int(os.environ.get("MARVINOS_PEER_SLOTS_TEXT", "2")),
}
BURST_SLOTS = int(os.environ.get("MARVINOS_PEER_BURST_SLOTS", "1"))
ACTIVE_PEER_WINDOW_SEC = float(os.environ.get("MARVINOS_PEER_ACTIVE_WINDOW_SEC", "120"))

_GPU_CONSUMING = frozenset(
    {
        "api/generate",
        "api/chat",
        "api/embeddings",
        "api/embed",
    }
)

_LOCK = threading.Lock()
_COLLECTION_RE = re.compile(r"^/?collections/([^/?#]+)")
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _cert_fingerprint() -> str:
    if not TLS_CERT_FILE.is_file():
        return ""
    try:
        pem = TLS_CERT_FILE.read_text(encoding="utf-8")
        der = ssl.PEM_cert_to_DER_cert(pem)
        return hashlib.sha256(der).hexdigest()
    except Exception:
        return ""


def _load_state() -> dict[str, Any]:
    if not PEERS_FILE.is_file():
        return {"pair_codes": {}, "peers": {}}
    try:
        data = json.loads(PEERS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("pair_codes", {})
            data.setdefault("peers", {})
            return data
    except Exception:
        pass
    return {"pair_codes": {}, "peers": {}}


def _save_state(data: dict[str, Any]) -> None:
    PEERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PEERS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o660)
    try:
        import grp

        os.chown(tmp, 0, grp.getgrnam("marvinos").gr_gid)
    except Exception:
        pass
    tmp.replace(PEERS_FILE)


def _extract_token(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    for hdr in ("x-marvinos-peer-token", "api-key"):
        val = (request.headers.get(hdr) or "").strip()
        if val:
            return val
    return ""


def _authenticate_peer(request: Request) -> dict[str, Any]:
    token = _extract_token(request)
    if _is_loopback_client(request):
        expected = load_local_api_token()
        provided = (request.headers.get(TOKEN_HEADER) or "").strip() or token
        if expected and token_matches(provided, expected):
            node = fleet_roster.load_node() or {}
            return {
                "peer_id": str(node.get("node_id") or _local_node_key()),
                "node_id": str(node.get("node_id") or _local_node_key()),
                "name": str(node.get("name") or socket.gethostname()),
                "role": str(node.get("role") or "thick"),
                "collection": str(node.get("collection") or ""),
                "fleet_auth": True,
            }
    if not token:
        raise HTTPException(status_code=401, detail="Missing peer credentials")
    fleet_member = fleet_roster.authenticate_fleet_token(token)
    if fleet_member is not None:
        return fleet_member
    raise HTTPException(status_code=403, detail="Fleet host token required")


def _normalize_role(raw: str | None) -> str:
    role = (raw or "").strip().lower()
    if role in SLOT_LIMITS:
        return role
    return "text"


def _normalize_priority(raw: str | None) -> str:
    pri = (raw or "").strip().lower()
    if pri in {"interactive", "chat", "ask"}:
        return "interactive"
    return "batch"


def _path_needs_gpu(subpath: str, method: str) -> bool:
    if method.upper() not in {"POST", "PUT"}:
        return False
    cleaned = subpath.lstrip("/")
    for prefix in _GPU_CONSUMING:
        if cleaned == prefix or cleaned.startswith(prefix + "/"):
            return True
    return False


class FairShareAccountant:
    """In-memory slot tracker with per-peer fair-share + burst + interactive bypass."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # peer_id -> role -> in_flight count
        self._in_flight: dict[str, dict[str, int]] = {}
        # peer_id -> last admission / status touch
        self._last_active: dict[str, float] = {}

    def touch(self, peer_id: str) -> None:
        with self._lock:
            self._last_active[peer_id] = time.time()

    def _active_peer_ids_unlocked(self, now: float) -> list[str]:
        active: list[str] = []
        # Fleet roster members (thick + thin) that recently touched this gateway.
        try:
            for m in fleet_roster.load_members(active_only=True):
                peer_id = str(m.get("node_id") or "").strip()
                if not peer_id or peer_id in active:
                    continue
                last = self._last_active.get(peer_id)
                if last is not None and (now - last) <= ACTIVE_PEER_WINDOW_SEC:
                    active.append(peer_id)
                elif peer_id in self._in_flight and any(
                    (self._in_flight.get(peer_id) or {}).values()
                ):
                    active.append(peer_id)
        except Exception:
            pass
        return sorted(set(active))

    def _totals_unlocked(self, role: str) -> tuple[int, int]:
        total = 0
        for roles in self._in_flight.values():
            total += int(roles.get(role, 0))
        return total, int(SLOT_LIMITS.get(role, 1))

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            active = self._active_peer_ids_unlocked(now)
            n = max(1, len(active))
            roles_out: dict[str, Any] = {}
            for role, limit in SLOT_LIMITS.items():
                used, _ = self._totals_unlocked(role)
                fair = max(1, limit // n)
                roles_out[role] = {
                    "slots_total": limit,
                    "slots_used": used,
                    "slots_free": max(0, limit - used),
                    "fair_share_per_peer": fair,
                    "burst_slots": BURST_SLOTS,
                }
            peers_out = []
            for peer_id in active:
                roles = self._in_flight.get(peer_id) or {}
                peers_out.append(
                    {
                        "peer_id": peer_id,
                        "in_flight": {r: int(roles.get(r, 0)) for r in SLOT_LIMITS},
                        "last_active_age_sec": round(
                            now - self._last_active.get(peer_id, now), 1
                        ),
                    }
                )
            return {
                "active_peers": n,
                "active_peer_ids": active,
                "roles": roles_out,
                "peers": peers_out,
            }

    def try_acquire(
        self, peer_id: str, role: str, *, priority: str = "batch"
    ) -> tuple[bool, str, int]:
        """Return (ok, reason, retry_after_sec)."""
        role = _normalize_role(role)
        priority = _normalize_priority(priority)
        now = time.time()
        with self._lock:
            self._last_active[peer_id] = now
            active = self._active_peer_ids_unlocked(now)
            if peer_id not in active:
                active.append(peer_id)
            n = max(1, len(active))
            limit = int(SLOT_LIMITS.get(role, 1))
            used_global, _ = self._totals_unlocked(role)
            peer_used = int((self._in_flight.get(peer_id) or {}).get(role, 0))
            fair = max(1, limit // n)

            if used_global >= limit:
                return False, f"role '{role}' saturated ({used_global}/{limit})", 3

            # Batch jobs are hard-capped to fair share (+ optional burst if spare).
            if priority != "interactive":
                if peer_used >= fair:
                    spare = limit - used_global
                    if peer_used < fair + BURST_SLOTS and spare > 0:
                        pass  # allow burst
                    else:
                        return (
                            False,
                            f"fair-share exhausted for '{role}' "
                            f"(peer {peer_used}/{fair}, active_peers={n})",
                            5,
                        )
            # Interactive may proceed whenever any global slot remains.

            bucket = self._in_flight.setdefault(peer_id, {})
            bucket[role] = peer_used + 1
            return True, "ok", 0

    def release(self, peer_id: str, role: str) -> None:
        role = _normalize_role(role)
        with self._lock:
            bucket = self._in_flight.get(peer_id)
            if not bucket:
                return
            cur = int(bucket.get(role, 0))
            if cur <= 1:
                bucket.pop(role, None)
            else:
                bucket[role] = cur - 1
            if not bucket:
                self._in_flight.pop(peer_id, None)


_ACCOUNTANT = FairShareAccountant()


def _nvidia_gpus() -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    out: list[dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        try:
            out.append(
                {
                    "index": int(parts[0]),
                    "name": parts[1],
                    "util_percent": float(parts[2]),
                    "mem_used_mib": float(parts[3]),
                    "mem_total_mib": float(parts[4]),
                    "mem_free_mib": max(0.0, float(parts[4]) - float(parts[3])),
                }
            )
        except ValueError:
            continue
    return out


def _ollama_loaded_models() -> list[dict[str, Any]]:
    try:
        with httpx.Client(timeout=3.0) as client:
            resp = client.get(f"{LOCAL_OLLAMA}/api/ps")
            if resp.status_code != 200:
                return []
            data = resp.json()
    except Exception:
        return []
    models = []
    for item in data.get("models") or []:
        if not isinstance(item, dict):
            continue
        models.append(
            {
                "name": item.get("name") or item.get("model") or "",
                "size_vram": item.get("size_vram") or item.get("size"),
                "expires_at": item.get("expires_at"),
            }
        )
    return models


class FleetJoinRequest(BaseModel):
    code: str
    client_hostname: str | None = None
    role: str = "thin"
    url: str | None = None
    cert_pem: str | None = None
    cert_sha256: str | None = None


class FleetRevokeRequest(BaseModel):
    target: str


_SVC_LOCK = threading.Lock()
_SVC_INFLIGHT: dict[str, int] = {"whisper": 0, "tts": 0}


def _svc_inc(name: str, delta: int) -> None:
    with _SVC_LOCK:
        _SVC_INFLIGHT[name] = max(0, int(_SVC_INFLIGHT.get(name, 0)) + delta)


def _host_telemetry() -> dict[str, Any]:
    cpu_load_1m = 0.0
    try:
        cpu_load_1m = round(float(os.getloadavg()[0]), 2)
    except OSError:
        pass
    cpu_cores = max(1, int(os.cpu_count() or 1))
    ram_avail_mb = 0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                ram_avail_mb = int(line.split()[1]) // 1024
                break
    except Exception:
        pass
    qdrant_ok = False
    qdrant_latency_ms: float | None = None
    try:
        t0 = time.monotonic()
        with httpx.Client(timeout=2.0) as client:
            r = client.get(f"{LOCAL_QDRANT}/readyz")
            qdrant_ok = r.status_code == 200
            qdrant_latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
    except Exception:
        qdrant_ok = False
    with _SVC_LOCK:
        whisper_busy = int(_SVC_INFLIGHT.get("whisper", 0))
        tts_busy = int(_SVC_INFLIGHT.get("tts", 0))
    return {
        "cpu_load_1m": cpu_load_1m,
        "cpu_cores": cpu_cores,
        "ram_avail_mb": ram_avail_mb,
        "qdrant_ok": qdrant_ok,
        "qdrant_latency_ms": qdrant_latency_ms,
        "whisper_in_flight": whisper_busy,
        "tts_in_flight": tts_busy,
        "replicas": _replica_summary(),
    }


def _db_cursor_and_rows(db_path: Path) -> tuple[int, int, int]:
    import sqlite3

    if not db_path.is_file():
        return 0, 0, 0
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            rows_cnt = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] or 0)
            if "file_sync_seq" in tables:
                mseq = int(
                    conn.execute("SELECT COALESCE(MAX(sync_seq), 0) FROM file_sync_seq").fetchone()[0]
                    or 0
                )
                if mseq > 0:
                    mid = int(
                        conn.execute(
                            "SELECT COALESCE(MAX(file_id), 0) FROM file_sync_seq WHERE sync_seq = ?",
                            (mseq,),
                        ).fetchone()[0]
                        or 0
                    )
                else:
                    mid = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM files").fetchone()[0] or 0)
            else:
                mseq = 0
                mid = int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM files").fetchone()[0] or 0)
            return mseq, mid, rows_cnt
        finally:
            conn.close()
    except Exception:
        return 0, 0, 0


def _local_node_key() -> str:
    return fleet_roster.my_node_id() or fleet_sync_state.safe_id(socket.gethostname())


def _replica_summary() -> dict[str, dict[str, int]]:
    """Lightweight summary of SQL + RAG watermarks held on this thick node."""
    out: dict[str, dict[str, int]] = {}
    me = _local_node_key()
    mseq, mid, rows_cnt = _db_cursor_and_rows(LOCAL_FSI_DB)
    out[me] = {"sql_seq": mseq, "sql_id": mid, "sql_rows": rows_cnt}
    for nid, rpath in fleet_sync_state.list_replica_dbs():
        s, i, c = _db_cursor_and_rows(rpath)
        out[nid] = {"sql_seq": s, "sql_id": i, "sql_rows": c}
    try:
        rag_wms = fleet_sync_state.SyncStateStore().all_rag_watermarks()
    except Exception:
        rag_wms = {}
    for col, seq in rag_wms.items():
        # Map marvinos_<nid> -> nid when possible
        key = col[len("marvinos_") :] if col.startswith("marvinos_") else col
        out.setdefault(key, {})["rag_seq"] = seq
    return out


def _broadcast_roster(signed_roster: dict[str, Any]) -> None:
    """Best-effort async push of a newly signed roster to all other active thick nodes."""
    my_tok = fleet_roster.my_fleet_token()
    if not my_tok:
        return
    peers = fleet_roster.active_thick_members(exclude_self=True)

    def _run() -> None:
        headers = {"Authorization": f"Bearer {my_tok}"}
        for m in peers:
            url = str(m.get("url") or "").rstrip("/")
            if not url:
                continue
            try:
                with httpx.Client(timeout=5.0, verify=fleet_roster.peer_ssl_verify(url)) as client:
                    client.post(f"{url}/peer/fleet/roster", headers=headers, json=signed_roster)
            except Exception:
                pass

    if peers:
        threading.Thread(target=_run, daemon=True, name="fleet-roster-broadcast").start()


def _sync_roster_once() -> None:
    """Pull latest signed roster from other active thick nodes."""
    if not fleet_roster.is_fleet_member():
        return
    my_tok = fleet_roster.my_fleet_token()
    if not my_tok:
        return
    headers = {"Authorization": f"Bearer {my_tok}"}
    for m in fleet_roster.active_thick_members(exclude_self=True):
        url = str(m.get("url") or "").rstrip("/")
        if not url:
            continue
        try:
            with httpx.Client(timeout=5.0, verify=fleet_roster.peer_ssl_verify(url)) as client:
                resp = client.get(f"{url}/peer/fleet/roster", headers=headers)
            if resp.status_code == 200:
                fleet_roster.merge_signed_roster(resp.json())
        except Exception:
            pass


_ROSTER_SYNC_STARTED = False


def _ensure_roster_sync_thread() -> None:
    global _ROSTER_SYNC_STARTED
    if _ROSTER_SYNC_STARTED:
        return
    _ROSTER_SYNC_STARTED = True
    interval = max(10.0, float(os.environ.get("MARVINOS_ROSTER_SYNC_INTERVAL", "30")))

    def _loop() -> None:
        while True:
            time.sleep(interval)
            try:
                _sync_roster_once()
            except Exception:
                pass

    threading.Thread(target=_loop, daemon=True, name="fleet-roster-sync").start()


app = FastAPI(title="MarvinOS Peer Gateway")


@app.on_event("startup")
def _on_startup() -> None:
    try:
        from marvinos_common.peer_links import purge_pairwise_leftovers

        purge_pairwise_leftovers()
    except Exception:
        pass
    _ensure_roster_sync_thread()


def _is_loopback_client(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    return host in {"127.0.0.1", "::1", "localhost"}


def _require_local_api_token(request: Request) -> None:
    """Require the same local API token file_api uses (header or Bearer)."""
    expected = load_local_api_token()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Local API token is not configured (/etc/marvinos/local-api.token)",
        )
    provided = (request.headers.get(TOKEN_HEADER) or "").strip()
    if not provided:
        auth = (request.headers.get("authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
    if not token_matches(provided, expected):
        raise HTTPException(
            status_code=401,
            detail=f"Local API token required (header {TOKEN_HEADER})",
        )


@app.get("/peer/health")
def peer_health() -> dict[str, Any]:
    node = fleet_roster.load_node()
    roster = fleet_roster.load_roster()
    return {
        "status": "ok",
        "hostname": socket.gethostname(),
        "fqdn": socket.getfqdn(),
        "cert_sha256": _cert_fingerprint(),
        "fleet_id": (node or {}).get("fleet_id") or "",
        "node_id": (node or {}).get("node_id") or "",
        "roster_version": int(((roster or {}).get("payload") or {}).get("version") or 0),
        "time": _utc_now(),
    }


@app.get("/peer/admin/status")
def peer_admin_status(request: Request) -> dict[str, Any]:
    """Loopback-only fair-share + GPU view for local ops / Web Console."""
    if not _is_loopback_client(request):
        raise HTTPException(status_code=403, detail="Loopback only")
    _require_local_api_token(request)
    node = fleet_roster.load_node()
    roster = fleet_roster.load_roster()
    return {
        "status": "ok",
        "hostname": socket.gethostname(),
        "fqdn": socket.getfqdn(),
        "time": _utc_now(),
        "fleet_id": (node or {}).get("fleet_id") or "",
        "node_id": (node or {}).get("node_id") or "",
        "roster_version": int(((roster or {}).get("payload") or {}).get("version") or 0),
        "gpus": _nvidia_gpus(),
        "loaded_models": _ollama_loaded_models(),
        "fair_share": _ACCOUNTANT.snapshot(),
        "slot_limits": SLOT_LIMITS,
        "burst_slots": BURST_SLOTS,
        "rag_concurrency": _local_rag_concurrency(),
        **_host_telemetry(),
    }


def _require_fleet_snapshot_peer(request: Request) -> dict[str, Any]:
    if not fleet_roster.is_fleet_member():
        raise HTTPException(status_code=403, detail="Snapshot transfer requires Fleet Group membership")
    token = _extract_token(request)
    member = fleet_roster.authenticate_fleet_token(token) if token else None
    if member is None:
        raise HTTPException(status_code=403, detail="Snapshot transfer requires a Fleet Group member token")
    return member


def _file_api_request(method: str, path: str, *, timeout: float, json_body: dict[str, Any] | None = None) -> httpx.Response:
    token = load_local_api_token()
    if not token:
        raise HTTPException(status_code=503, detail="Local API token is not configured")
    transport = httpx.HTTPTransport(uds=file_api_sock_path())
    with httpx.Client(transport=transport, timeout=timeout) as client:
        return client.request(
            method,
            f"http://localhost{path}",
            headers={TOKEN_HEADER: token},
            json=json_body,
        )


@app.get("/peer/models")
def peer_models(request: Request) -> dict[str, Any]:
    _require_fleet_snapshot_peer(request)
    response = _file_api_request("GET", "/ops/models/receive-status", timeout=30.0)
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail=response.text or "Model list failed")
    return response.json()


@app.post("/peer/models/pull")
async def peer_models_pull(request: Request) -> dict[str, Any]:
    _require_fleet_snapshot_peer(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Model pull needs a JSON body") from exc
    response = _file_api_request(
        "POST",
        "/ops/models/receive-pull",
        timeout=900.0,
        json_body=body if isinstance(body, dict) else {},
    )
    if response.status_code != 200:
        raise HTTPException(status_code=response.status_code, detail=response.text or "Model pull failed")
    return response.json()


@app.post("/peer/models/apply")
async def peer_models_apply(request: Request) -> dict[str, Any]:
    _require_fleet_snapshot_peer(request)
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Model apply needs a JSON body") from exc
    response = _file_api_request(
        "POST",
        "/ops/models/receive-apply",
        timeout=900.0,
        json_body=body if isinstance(body, dict) else {},
    )
    if response.status_code != 200:
        raise HTTPException(status_code=response.status_code, detail=response.text or "Model apply failed")
    return response.json()


def _relay_file_api(response: httpx.Response, fallback: str) -> dict[str, Any]:
    if response.status_code != 200:
        detail: Any = response.text or fallback
        try:
            detail = response.json().get("detail") or detail
        except Exception:
            pass
        raise HTTPException(status_code=response.status_code, detail=detail)
    return response.json()


@app.get("/peer/deep-thinking")
def peer_deep_thinking(request: Request) -> dict[str, Any]:
    _require_fleet_snapshot_peer(request)
    response = _file_api_request("GET", "/ops/deep-thinking/receive-status", timeout=15.0)
    return _relay_file_api(response, "Deep thinking status failed")


@app.post("/peer/deep-thinking/run")
async def peer_deep_thinking_run(request: Request) -> Response:
    _require_fleet_snapshot_peer(request)
    token = load_local_api_token()
    if not token:
        raise HTTPException(status_code=503, detail="Local API token is not configured")
    body = await request.body()
    if len(body) > 1_000_000:
        raise HTTPException(status_code=413, detail="Deep thinking request is too large")
    client = httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=file_api_sock_path()),
        timeout=httpx.Timeout(120.0, connect=10.0),
    )
    req = client.build_request(
        "POST",
        "http://localhost/ops/deep-thinking/receive-run",
        headers={TOKEN_HEADER: token, "Content-Type": "application/json"},
        content=body,
    )
    try:
        upstream = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"File API unavailable: {exc}") from exc

    async def _stream():
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        _stream(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
    )


@app.get("/peer/snapshots/capability")
def peer_snapshot_capability(request: Request) -> dict[str, Any]:
    _require_fleet_snapshot_peer(request)
    response = _file_api_request("GET", "/ops/snapshots/receive-capability", timeout=30.0)
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail=response.text or "Snapshot capability check failed")
    payload = response.json()
    from marvinos_common.snapshot_transfer import require_pq_transport
    from marvinos_common.snapshots import SnapshotError

    try:
        require_pq_transport()
    except SnapshotError as exc:
        payload["can_receive"] = False
        payload["reason"] = str(exc)
    return payload


@app.post("/peer/snapshots/receive")
async def peer_snapshot_receive(request: Request) -> dict[str, Any]:
    _require_fleet_snapshot_peer(request)
    from marvinos_common.snapshot_transfer import INCOMING_DIR, require_pq_transport
    from marvinos_common.snapshots import SnapshotError

    try:
        require_pq_transport()
    except SnapshotError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    capability = _file_api_request("GET", "/ops/snapshots/receive-capability", timeout=30.0)
    if capability.status_code != 200:
        raise HTTPException(status_code=502, detail="Snapshot capability check failed")
    cap = capability.json()
    if not cap.get("can_receive"):
        raise HTTPException(status_code=403, detail=cap.get("reason") or "This host cannot receive snapshots")
    INCOMING_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(INCOMING_DIR, 0o770)
    except OSError:
        pass
    dest = INCOMING_DIR / f"recv-{secrets.token_hex(8)}.tar"
    try:
        with dest.open("wb") as fh:
            async for chunk in request.stream():
                fh.write(chunk)
        applied = _file_api_request(
            "POST",
            "/ops/snapshots/receive-apply",
            timeout=24 * 3600,
            json_body={"path": str(dest)},
        )
    finally:
        if dest.exists():
            dest.unlink(missing_ok=True)
    if applied.status_code != 200:
        detail = applied.text
        try:
            detail = applied.json().get("detail") or detail
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=detail or "Snapshot receive failed")
    return applied.json()


@app.get("/peer/status")
def peer_status(request: Request) -> dict[str, Any]:
    peer = _authenticate_peer(request)
    _ACCOUNTANT.touch(str(peer["peer_id"]))
    fair = _ACCOUNTANT.snapshot()
    # Annotate caller's own limits for easy client-side decisions.
    n = max(1, int(fair.get("active_peers") or 1))
    my_id = str(peer["peer_id"])
    my_inflight = next(
        (p for p in fair.get("peers") or [] if p.get("peer_id") == my_id),
        {"in_flight": {}},
    )
    my_limits = {}
    for role, info in (fair.get("roles") or {}).items():
        fair_share = max(1, int(info.get("slots_total") or 1) // n)
        my_limits[role] = {
            "fair_share": fair_share,
            "in_flight": int((my_inflight.get("in_flight") or {}).get(role, 0)),
            "slots_free_global": int(info.get("slots_free") or 0),
            "can_accept_batch": int((my_inflight.get("in_flight") or {}).get(role, 0))
            < fair_share + (BURST_SLOTS if int(info.get("slots_free") or 0) > 0 else 0)
            and int(info.get("slots_free") or 0) > 0,
        }
    node = fleet_roster.load_node()
    roster = fleet_roster.load_roster()
    return {
        "status": "ok",
        "hostname": socket.gethostname(),
        "fqdn": socket.getfqdn(),
        "time": _utc_now(),
        "cert_sha256": _cert_fingerprint(),
        "fleet_id": (node or {}).get("fleet_id") or "",
        "node_id": (node or {}).get("node_id") or "",
        "roster_version": int(((roster or {}).get("payload") or {}).get("version") or 0),
        "ollama": LOCAL_OLLAMA,
        "gpus": _nvidia_gpus(),
        "loaded_models": _ollama_loaded_models(),
        "rag_concurrency": _local_rag_concurrency(),
        "gpu_benchmark_active": gpu_bench.is_active(),
        "gpu_busy": gpu_session.active(),
        "gpu_parked": gpu_park.parked_for(LOCAL_OLLAMA) is not None,
        "fair_share": fair,
        **_host_telemetry(),
        "caller": {
            "peer_id": my_id,
            "name": peer.get("name"),
            "role": peer.get("role") or "peer",
            "collection": peer.get("collection"),
            "limits": my_limits,
        },
    }


_JOIN_FAILS: dict[str, list[float]] = {}
_JOIN_FAIL_LOCK = threading.Lock()
_JOIN_MAX_FAILS = 8
_JOIN_FAIL_WINDOW_SEC = 600.0


def _join_client_key(request: Request | None) -> str:
    if request is None or request.client is None:
        return "unknown"
    return str(request.client.host or "unknown")


def _join_rate_limited(client_key: str) -> bool:
    now = time.time()
    with _JOIN_FAIL_LOCK:
        hits = [t for t in _JOIN_FAILS.get(client_key, []) if now - t < _JOIN_FAIL_WINDOW_SEC]
        _JOIN_FAILS[client_key] = hits
        return len(hits) >= _JOIN_MAX_FAILS


def _record_join_failure(client_key: str) -> None:
    with _JOIN_FAIL_LOCK:
        hits = _JOIN_FAILS.setdefault(client_key, [])
        hits.append(time.time())


@app.post("/peer/fleet/join")
def fleet_join(req: FleetJoinRequest, request: Request) -> dict[str, Any]:
    """Admit a thick or thin host into the Fleet Group using a one-time invite code."""
    if not fleet_roster.is_fleet_member():
        raise HTTPException(
            status_code=400,
            detail="This host has not initialized a Fleet Group (run 'sudo marvinos-peer fleet init' first)",
        )
    if not fleet_roster.has_root_key():
        raise HTTPException(
            status_code=403,
            detail=(
                "Cluster root key is sealed on this host; unlock it for enrollment "
                "(sudo marvinos-peer fleet root unlock --key <backup>)"
            ),
        )
    client_key = _join_client_key(request)
    if _join_rate_limited(client_key):
        raise HTTPException(
            status_code=429,
            detail="Too many failed fleet join attempts; try again later",
        )
    code = (req.code or "").strip().upper()
    if not code:
        _record_join_failure(client_key)
        raise HTTPException(status_code=400, detail="Invite code required")
    now_ts = time.time()
    with _LOCK:
        state = _load_state()
        codes = state.get("pair_codes") or {}
        for k in list(codes.keys()):
            if float((codes.get(k) or {}).get("expires_ts") or 0) < now_ts:
                codes.pop(k, None)
        entry = codes.pop(code, None)
        _save_state(state)
    if not entry or not entry.get("fleet_invite"):
        _record_join_failure(client_key)
        raise HTTPException(status_code=403, detail="Invalid or expired invite code")

    # Invite codes are not pinned to a role. The joining host reports thin or thick.
    req_role = (req.role or "thin").strip().lower()
    role = req_role if req_role in {"thick", "thin"} else "thin"
    if role == "thick" and not (req.url or "").strip():
        raise HTTPException(status_code=400, detail="Thick node join requires gateway URL")

    node_id = str(entry.get("peer_id") or secrets.token_hex(6))
    name = str(entry.get("name") or req.client_hostname or node_id).strip()
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", node_id)[:32]
    collection = f"marvinos_{safe_id}"
    token = secrets.token_urlsafe(32)
    try:
        signed_roster = fleet_roster.add_or_update_member(
            node_id=node_id,
            name=name,
            role=role,
            url=(req.url or "").strip(),
            collection=collection,
            cert_sha256=(req.cert_sha256 or "").strip(),
            cert_pem=(req.cert_pem or "").strip(),
            token_sha256=fleet_roster.hash_token(token),
        )
    except fleet_roster.FleetRosterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _broadcast_roster(signed_roster)
    ca_pub = fleet_roster.ca_pub_file().read_text(encoding="utf-8")
    fleet_id = str((signed_roster.get("payload") or {}).get("fleet_id") or "")
    return {
        "fleet_id": fleet_id,
        "node_id": node_id,
        "name": name,
        "role": role,
        "collection": collection,
        "token": token,
        "ca_pub": ca_pub,
        # Offline cluster root: never distribute the private key to joiners.
        "ca_key": "",
        "roster": signed_roster,
        "provider_hostname": socket.gethostname(),
        "cert_sha256": _cert_fingerprint(),
        "slot_limits": SLOT_LIMITS,
    }


@app.get("/peer/fleet/roster")
def get_fleet_roster(request: Request) -> dict[str, Any]:
    if _is_loopback_client(request):
        _require_local_api_token(request)
    else:
        _authenticate_peer(request)
    roster = fleet_roster.load_roster()
    if not roster:
        raise HTTPException(status_code=404, detail="Not part of a Fleet Group")
    return roster


@app.post("/peer/fleet/roster")
async def push_fleet_roster(request: Request) -> dict[str, Any]:
    if _is_loopback_client(request):
        _require_local_api_token(request)
    else:
        peer = _authenticate_peer(request)
        # Same gate as fleet_revoke: only fleet-authenticated thick peers (not legacy
        # pairwise peers that lack fleet_auth).
        if not (peer.get("fleet_auth") and str(peer.get("role") or "") == "thick"):
            raise HTTPException(status_code=403, detail="Only thick nodes may push rosters")
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON roster") from exc
    updated, reason = fleet_roster.merge_signed_roster(body)
    if not updated and ("signature" in reason or "mismatch" in reason):
        raise HTTPException(status_code=403, detail=reason)
    return {"updated": updated, "reason": reason}


@app.post("/peer/fleet/revoke")
def fleet_revoke(req: FleetRevokeRequest, request: Request) -> dict[str, Any]:
    if _is_loopback_client(request):
        _require_local_api_token(request)
    else:
        peer = _authenticate_peer(request)
        if not (peer.get("fleet_auth") and str(peer.get("role") or "") == "thick"):
            raise HTTPException(status_code=403, detail="Only thick nodes may revoke members")
    if not fleet_roster.has_root_key():
        raise HTTPException(
            status_code=403,
            detail=(
                "Cluster root key is sealed; unlock to revoke "
                "(sudo marvinos-peer fleet root unlock --key <backup>)"
            ),
        )
    signed, count = fleet_roster.revoke_member(req.target)
    if not count or not signed:
        raise HTTPException(status_code=404, detail=f"No active member matching '{req.target}'")
    _broadcast_roster(signed)
    return {
        "revoked": count,
        "version": int((signed.get("payload") or {}).get("version") or 0),
    }


@app.get("/peer/hash/{sha256}")
def peer_hash_lookup(sha256: str, request: Request, parts: str = "text,rag,vision") -> dict[str, Any]:
    """Return cached content-derived metadata/embeddings for ``sha256`` (any user).

    The caller proves possession of the file by supplying its full 64-hex SHA-256.
    No file paths are disclosed — only derived summary/vision/embedding payloads so
    paired hosts can skip redundant GPU work.
    """
    import sqlite3

    _authenticate_peer(request)
    digest = (sha256 or "").strip().lower()
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise HTTPException(status_code=400, detail="Valid 64-hex sha256 required")
    want = {p.strip().lower() for p in (parts or "").split(",") if p.strip()}
    if not want:
        want = {"text", "rag", "vision"}
    result: dict[str, Any] = {"found": False, "sha256": digest}
    db_candidates: list[Path] = []
    if LOCAL_FSI_DB.is_file():
        db_candidates.append(LOCAL_FSI_DB)
    for _nid, rpath in fleet_sync_state.list_replica_dbs():
        db_candidates.append(rpath)
    if not db_candidates:
        return result

    for db_path in db_candidates:
        if all(k in result for k in want):
            break
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
        except Exception:
            continue
        try:
            if "text" in want and "text" not in result:
                row = conn.execute(
                    """
                    SELECT summary, tags, fact_card, summary_prompt_version
                    FROM files
                    WHERE deleted = 0 AND parent_id IS NULL AND sha256 = ?
                      AND processing_status IN ('indexed', 'unchanged')
                      AND summary IS NOT NULL AND summary != ''
                    ORDER BY COALESCE(hidden_duplicate, 0) ASC, updated_at DESC, id ASC
                    LIMIT 1
                    """,
                    (digest,),
                ).fetchone()
                if row:
                    result["text"] = {
                        "summary": row["summary"],
                        "tags": row["tags"],
                        "fact_card": row["fact_card"],
                        "summary_prompt_version": row["summary_prompt_version"],
                    }
                    result["found"] = True

            if "vision" in want and "vision" not in result:
                rows = conn.execute(
                    """
                    SELECT image_description, summary, tags, fact_card, vision_prompt_version
                    FROM files
                    WHERE deleted = 0 AND parent_id IS NULL AND sha256 = ?
                      AND image_description IS NOT NULL AND image_description != ''
                    ORDER BY COALESCE(hidden_duplicate, 0) ASC, updated_at DESC, id ASC
                    LIMIT 20
                    """,
                    (digest,),
                ).fetchall()
                from marvinos_common.vision_text import is_real_vision_description

                for row in rows:
                    if is_real_vision_description(row["image_description"]):
                        result["vision"] = {
                            "image_description": row["image_description"],
                            "summary": row["summary"],
                            "tags": row["tags"],
                            "fact_card": row["fact_card"],
                            "vision_prompt_version": row["vision_prompt_version"],
                        }
                        result["found"] = True
                        break

            if "rag" in want and "rag" not in result and db_path == LOCAL_FSI_DB:
                rag_payload = _lookup_local_rag_vectors(conn, digest)
                if rag_payload:
                    result["rag"] = rag_payload
                    result["found"] = True
        finally:
            try:
                conn.close()
            except Exception:
                pass

    return result


def _lookup_local_rag_vectors(conn: Any, digest: str) -> dict[str, Any] | None:
    """Fetch pre-computed chunk embeddings for ``digest`` from sidecar or local Qdrant."""
    # 1) Fast path: recorded sidecar file on disk (no Qdrant round-trip).
    try:
        sc = conn.execute(
            "SELECT sidecar_path, model FROM embedding_sidecars WHERE sha256 = ? LIMIT 1",
            (digest,),
        ).fetchone()
        if sc and sc["sidecar_path"]:
            p = Path(str(sc["sidecar_path"]))
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                chunks = data.get("chunks") if isinstance(data, dict) else None
                if (
                    isinstance(chunks, list)
                    and chunks
                    and str(data.get("sha256") or "").lower() == digest
                ):
                    return {
                        "model": str(data.get("model") or sc["model"] or LOCAL_EMBEDDING_MODEL),
                        "chunks": [
                            {
                                "chunk_index": int(c.get("chunk_index", i)),
                                "text": str(c.get("text") or ""),
                                "vector": c["vector"],
                            }
                            for i, c in enumerate(chunks)
                            if isinstance(c, dict) and isinstance(c.get("vector"), list) and c["vector"]
                        ],
                    }
    except Exception:
        pass

    # 2) Fallback: scroll local Qdrant by donor's qdrant_document_id.
    try:
        row = conn.execute(
            """
            SELECT qdrant_document_id FROM files
            WHERE deleted = 0 AND parent_id IS NULL AND sha256 = ?
              AND rag_status = 'indexed'
              AND qdrant_document_id IS NOT NULL AND qdrant_document_id != ''
            ORDER BY COALESCE(hidden_duplicate, 0) ASC, updated_at DESC, id ASC
            LIMIT 1
            """,
            (digest,),
        ).fetchone()
        if not row or not row["qdrant_document_id"]:
            return None
        doc_id = str(row["qdrant_document_id"])
        headers = {"api-key": LOCAL_QDRANT_KEY} if LOCAL_QDRANT_KEY else {}
        points: list[dict[str, Any]] = []
        offset: Any = None
        with httpx.Client(timeout=10.0) as client:
            for _ in range(16):  # cap at 16 pages (4096 chunks)
                body: dict[str, Any] = {
                    "filter": {"must": [{"key": "document_id", "match": {"value": doc_id}}]},
                    "limit": 256,
                    "with_payload": True,
                    "with_vector": True,
                }
                if offset is not None:
                    body["offset"] = offset
                resp = client.post(
                    f"{LOCAL_QDRANT}/collections/{LOCAL_QDRANT_COLLECTION}/points/scroll",
                    headers=headers,
                    json=body,
                )
                if resp.status_code != 200:
                    break
                res = resp.json().get("result") or {}
                batch = res.get("points") or []
                points.extend(batch)
                offset = res.get("next_page_offset")
                if offset is None or not batch:
                    break
        if not points:
            return None
        chunks_out: list[dict[str, Any]] = []
        for i, pt in enumerate(points):
            vec = pt.get("vector")
            payload = pt.get("payload") or {}
            if isinstance(vec, list) and vec:
                chunks_out.append(
                    {
                        "chunk_index": int(payload.get("chunk_index", i)),
                        "text": str(payload.get("chunk_text") or ""),
                        "vector": vec,
                    }
                )
        chunks_out.sort(key=lambda c: c["chunk_index"])
        if chunks_out:
            return {"model": LOCAL_EMBEDDING_MODEL, "chunks": chunks_out}
    except Exception:
        pass
    return None


async def _proxy(
    request: Request,
    upstream_base: str,
    subpath: str,
    *,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 300.0,
    slot: tuple[str, str] | None = None,
    svc_counter: str | None = None,
) -> Response:
    """Proxy to upstream. If ``slot=(peer_id, role)`` or ``svc_counter`` is set,
    hold it until the response body finishes streaming."""
    url = f"{upstream_base}/{subpath.lstrip('/')}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _HOP_BY_HOP
        and k.lower()
        not in {
            "authorization",
            "x-marvinos-peer-token",
            "api-key",
            "x-marvinos-role",
            "x-marvinos-priority",
        }
    }
    if extra_headers:
        headers.update(extra_headers)
    body = await request.body()

    if svc_counter:
        _svc_inc(svc_counter, 1)

    client = httpx.AsyncClient(timeout=timeout)
    req = client.build_request(request.method, url, headers=headers, content=body)
    try:
        upstream = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        if slot:
            _ACCOUNTANT.release(slot[0], slot[1])
        if svc_counter:
            _svc_inc(svc_counter, -1)
        raise HTTPException(status_code=502, detail=f"Upstream unavailable: {exc}") from exc

    resp_headers = {
        k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_BY_HOP
    }

    async def _stream():
        try:
            # Raw (still-encoded) bytes: upstream's Content-Encoding header is
            # forwarded verbatim, so decoding here would corrupt the body.
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()
            if slot:
                _ACCOUNTANT.release(slot[0], slot[1])
            if svc_counter:
                _svc_inc(svc_counter, -1)

    return StreamingResponse(
        _stream(),
        status_code=upstream.status_code,
        headers=resp_headers,
        media_type=upstream.headers.get("content-type"),
    )


@app.api_route("/peer/ollama/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "HEAD"])
async def proxy_ollama(subpath: str, request: Request) -> Response:
    peer = _authenticate_peer(request)
    peer_id = str(peer["peer_id"])
    _ACCOUNTANT.touch(peer_id)

    if _path_needs_gpu(subpath, request.method):
        if gpu_park.parked_for(LOCAL_OLLAMA) is not None:
            raise HTTPException(
                status_code=429,
                detail="GPU is holding a deep-thinking model",
                headers={"Retry-After": "10"},
            )
        if gpu_session.active():
            raise HTTPException(
                status_code=429,
                detail="GPU reserved for an active voice session",
                headers={"Retry-After": "5"},
            )
        if gpu_bench.is_active():
            raise HTTPException(
                status_code=429,
                detail="GPU benchmark in progress on this host",
                headers={"Retry-After": "20"},
            )
        role = _normalize_role(request.headers.get("x-marvinos-role"))
        priority = _normalize_priority(request.headers.get("x-marvinos-priority"))
        ok, reason, retry_after = _ACCOUNTANT.try_acquire(
            peer_id, role, priority=priority
        )
        if not ok:
            raise HTTPException(
                status_code=429,
                detail=reason,
                headers={"Retry-After": str(max(1, retry_after))},
            )
        return await _proxy(
            request,
            LOCAL_OLLAMA,
            subpath,
            timeout=600.0,
            slot=(peer_id, role),
        )

    return await _proxy(request, LOCAL_OLLAMA, subpath, timeout=120.0)


_QDRANT_READ_SUFFIXES = ("/points/search", "/points/scroll", "/points/count", "/points/query")


def _is_qdrant_read(subpath: str, method: str) -> bool:
    m = method.upper()
    if m in {"GET", "HEAD"}:
        return True
    if m == "POST":
        s = "/" + subpath.lstrip("/").rstrip("/")
        return any(s.endswith(sfx) for sfx in _QDRANT_READ_SUFFIXES)
    return False


def _record_qdrant_proxy_oplog(subpath: str, method: str, raw_body: bytes) -> None:
    """Capture thin/peer Qdrant writes into local rag_oplog for async replication."""
    m = _COLLECTION_RE.match(subpath.lstrip("/"))
    if not m or not raw_body:
        return
    col = m.group(1)
    if not col.startswith("marvinos_"):
        return
    cleaned = "/" + subpath.lstrip("/").rstrip("/")
    meth = method.upper()
    try:
        if meth == "PUT" and cleaned.endswith("/points"):
            payload = json.loads(raw_body.decode("utf-8"))
            doc_ids = {
                str((pt.get("payload") or {}).get("document_id") or "")
                for pt in (payload.get("points") or [])
                if isinstance(pt, dict)
            }
            for did in doc_ids:
                if did:
                    fleet_sync_state.safe_record_rag_op(col, "upsert", did)
        elif meth == "POST" and cleaned.endswith("/points/delete"):
            payload = json.loads(raw_body.decode("utf-8"))
            must = ((payload.get("filter") or {}).get("must") or [])
            for cond in must:
                if isinstance(cond, dict) and cond.get("key") == "document_id":
                    match = cond.get("match") or {}
                    if "value" in match:
                        fleet_sync_state.safe_record_rag_op(col, "delete", str(match["value"]))
                    for val in match.get("any") or []:
                        fleet_sync_state.safe_record_rag_op(col, "delete", str(val))
    except Exception:
        pass


@app.api_route("/peer/qdrant/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"])
async def proxy_qdrant(subpath: str, request: Request) -> Response:
    peer = _authenticate_peer(request)
    allowed_col = str(peer.get("collection") or "")
    is_fleet = bool(peer.get("fleet_auth"))
    is_thick = is_fleet and str(peer.get("role") or "") == "thick"
    m = _COLLECTION_RE.match(subpath.lstrip("/"))
    if m:
        target_col = m.group(1)
        if is_thick and target_col.startswith("marvinos_"):
            pass  # Thick fleet members may sync/read/write any fleet collection.
        elif is_fleet and target_col.startswith("marvinos_") and _is_qdrant_read(subpath, request.method):
            pass  # Fleet members may read/search any fleet collection (opt-in fleet search).
        elif not allowed_col or target_col != allowed_col:
            raise HTTPException(
                status_code=403,
                detail=f"Peer may only access collection '{allowed_col}'",
            )
    raw_body = await request.body() if not _is_qdrant_read(subpath, request.method) else b""
    extra = {"api-key": LOCAL_QDRANT_KEY} if LOCAL_QDRANT_KEY else {}
    resp = await _proxy(request, LOCAL_QDRANT, subpath, extra_headers=extra, timeout=120.0)
    if raw_body and 200 <= resp.status_code < 300:
        _record_qdrant_proxy_oplog(subpath, request.method, raw_body)
    return resp


# ---------------------------------------------------------------------------
# Distributed SQLite & Qdrant Replication Endpoints (Phases 3 & 4)
# ---------------------------------------------------------------------------


def _require_fleet_sync_peer(request: Request) -> dict[str, Any]:
    """Fleet host token only. Pairwise peers.json is not accepted on sync routes."""
    if _is_loopback_client(request):
        _require_local_api_token(request)
        return {
            "peer_id": _local_node_key(),
            "node_id": _local_node_key(),
            "role": "thick",
            "fleet_auth": True,
        }
    token = _extract_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Missing peer credentials")
    member = fleet_roster.authenticate_fleet_token(token)
    if member is None:
        raise HTTPException(status_code=403, detail="Fleet host token required")
    return member


def _require_thick_fleet_sync_peer(request: Request) -> dict[str, Any]:
    peer = _require_fleet_sync_peer(request)
    if str(peer.get("role") or "") != "thick":
        raise HTTPException(status_code=403, detail="Thick fleet member required")
    return peer


def _sync_caller_node_id(peer: dict[str, Any]) -> str:
    return fleet_sync_state.safe_id(str(peer.get("node_id") or peer.get("peer_id") or ""))


def _sql_cursor_for_node(node_id: str) -> dict[str, int]:
    sid = fleet_sync_state.safe_id(node_id)
    if not sid:
        return {"seq": 0, "after_id": 0}
    db_path = _resolve_db_for_node(sid)
    if db_path is None:
        return {"seq": 0, "after_id": 0}
    seq, after_id, _rows = _db_cursor_and_rows(db_path)
    return {"seq": seq, "after_id": after_id}


def _full_sql_watermark_map() -> dict[str, dict[str, int]]:
    me = _local_node_key()
    sql_map: dict[str, dict[str, int]] = {}
    mseq, mid, rows_cnt = _db_cursor_and_rows(LOCAL_FSI_DB)
    try:
        local_sz = LOCAL_FSI_DB.stat().st_size if LOCAL_FSI_DB.is_file() else 0
    except OSError:
        local_sz = 0
    sql_map[me] = {"seq": mseq, "after_id": mid, "rows": rows_cnt, "size_bytes": local_sz}
    for nid, rpath in fleet_sync_state.list_replica_dbs():
        s, i, c = _db_cursor_and_rows(rpath)
        try:
            rsz = rpath.stat().st_size if rpath.is_file() else 0
        except OSError:
            rsz = 0
        sql_map[nid] = {"seq": s, "after_id": i, "rows": c, "size_bytes": rsz}
    return sql_map


def _resolve_db_for_node(node_id: str) -> Path | None:
    sid = fleet_sync_state.safe_id(node_id)
    if not sid:
        return None
    if sid == _local_node_key():
        return LOCAL_FSI_DB if LOCAL_FSI_DB.is_file() else None
    rpath = fleet_sync_state.replica_db_path(sid)
    return rpath if rpath.is_file() else None


def _qdrant_collections_info() -> dict[str, dict[str, Any]]:
    hdrs = {"api-key": LOCAL_QDRANT_KEY} if LOCAL_QDRANT_KEY else {}
    out: dict[str, dict[str, Any]] = {}
    rag_wms: dict[str, int] = {}
    try:
        rag_wms = fleet_sync_state.SyncStateStore().all_rag_watermarks()
    except Exception:
        pass
    try:
        with httpx.Client(timeout=5.0) as client:
            r = client.get(f"{LOCAL_QDRANT}/collections", headers=hdrs)
            if r.status_code != 200:
                return out
            cols = ((r.json() or {}).get("result") or {}).get("collections") or []
            for c in cols:
                name = str((c or {}).get("name") or "")
                if not name.startswith("marvinos_"):
                    continue
                pts = 0
                try:
                    cr = client.get(f"{LOCAL_QDRANT}/collections/{name}", headers=hdrs)
                    if cr.status_code == 200:
                        pts = int(((cr.json() or {}).get("result") or {}).get("points_count") or 0)
                except Exception:
                    pass
                out[name] = {
                    "seq": int(rag_wms.get(name, 0)),
                    "points_count": pts,
                }
    except Exception:
        pass
    return out


@app.get("/peer/sync/watermarks")
def peer_sync_watermarks(request: Request) -> dict[str, Any]:
    peer = _require_fleet_sync_peer(request)
    me = _local_node_key()
    if str(peer.get("role") or "") != "thick":
        caller_nid = _sync_caller_node_id(peer)
        sql_map = {caller_nid: _sql_cursor_for_node(caller_nid)} if caller_nid else {}
        return {
            "node_id": me,
            "sql": sql_map,
            "time": _utc_now(),
        }
    return {
        "node_id": me,
        "hostname": socket.gethostname(),
        "sql": _full_sql_watermark_map(),
        "rag": _qdrant_collections_info(),
        "time": _utc_now(),
    }


@app.get("/peer/sync/sql/{node_id}/delta")
def peer_sync_sql_delta(
    node_id: str,
    request: Request,
    since_seq: int = 0,
    after_id: int = 0,
    limit: int = 200,
) -> dict[str, Any]:
    _require_thick_fleet_sync_peer(request)
    db_path = _resolve_db_for_node(node_id)
    if db_path is None:
        raise HTTPException(status_code=404, detail=f"No SQL database for node '{node_id}'")
    lim = max(1, min(int(limit), 500))
    repo = FSIRepository(db_path)
    rows = repo.export_delta_rows(since_seq=since_seq, after_id=after_id, limit=lim + 1)
    has_more = len(rows) > lim
    batch = rows[:lim]
    next_seq = int(batch[-1]["sync_seq"]) if batch else int(since_seq)
    next_id = int(batch[-1]["id"]) if batch else int(after_id)
    return {
        "node_id": fleet_sync_state.safe_id(node_id),
        "rows": batch,
        "next_seq": next_seq,
        "next_id": next_id,
        "has_more": has_more,
    }


@app.get("/peer/sync/sql/{node_id}/snapshot")
def peer_sync_sql_snapshot(node_id: str, request: Request) -> Response:
    """Stream a consistent online gzipped SQLite snapshot using conn.backup()."""
    import gzip
    import sqlite3
    import tempfile

    _require_thick_fleet_sync_peer(request)
    db_path = _resolve_db_for_node(node_id)
    if db_path is None:
        raise HTTPException(status_code=404, detail=f"No SQL database for node '{node_id}'")
    try:
        db_size = db_path.stat().st_size
    except OSError:
        db_size = 0
    if db_size > 256 * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail="Database exceeds 256 MiB snapshot cap; use incremental /delta sync",
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="marvinos-snap-"))
    snap_db = tmp_dir / "snap.db"
    snap_gz = tmp_dir / "snap.db.gz"
    try:
        src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
        dst = sqlite3.connect(str(snap_db))
        try:
            src.backup(dst, pages=250)
        finally:
            dst.close()
            src.close()
        mseq, mid, _ = _db_cursor_and_rows(snap_db)
        with snap_db.open("rb") as f_in, gzip.open(snap_gz, "wb", compresslevel=3) as f_out:
            while True:
                buf = f_in.read(256 * 1024)
                if not buf:
                    break
                f_out.write(buf)
        snap_db.unlink(missing_ok=True)
    except Exception as exc:
        import shutil

        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Snapshot failed: {exc}") from exc

    def _iter_gz():
        import shutil

        try:
            with snap_gz.open("rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return StreamingResponse(
        _iter_gz(),
        media_type="application/gzip",
        headers={
            "X-MarvinOS-Sync-Seq": str(mseq),
            "X-MarvinOS-Sync-Id": str(mid),
            "X-MarvinOS-Node-Id": fleet_sync_state.safe_id(node_id),
        },
    )


class SqlPushRequest(BaseModel):
    node_id: str
    rows: list[dict[str, Any]]


@app.post("/peer/sync/sql/push")
def peer_sync_sql_push(req: SqlPushRequest, request: Request) -> dict[str, Any]:
    """Accept bounded SQLite delta rows from a thin client into its thick replica."""
    peer = _require_fleet_sync_peer(request)
    target_nid = fleet_sync_state.safe_id(req.node_id)
    if not target_nid:
        raise HTTPException(status_code=400, detail="Valid node_id required")
    caller_role = str(peer.get("role") or "")
    caller_nid = _sync_caller_node_id(peer)
    if caller_role != "thin":
        raise HTTPException(status_code=403, detail="Only a thin fleet member may push SQL replica rows")
    if not caller_nid or target_nid != caller_nid:
        raise HTTPException(status_code=403, detail="Thin node may only push its own SQL replica")
    if len(req.rows) > 500:
        raise HTTPException(status_code=400, detail="Batch exceeds 500-row limit")
    if target_nid == _local_node_key():
        raise HTTPException(status_code=400, detail="Cannot overwrite local authoritative DB via push")

    rpath = fleet_sync_state.replica_db_path(target_nid)
    rpath.parent.mkdir(parents=True, exist_ok=True)
    repo = FSIRepository(rpath)
    repo.init_db()
    repo.mark_as_replica(target_nid)
    applied = repo.apply_replica_rows(req.rows)
    mseq, mid = repo.current_sync_cursor()
    return {"node_id": target_nid, "applied": applied, "seq": mseq, "after_id": mid}


@app.get("/peer/sync/rag/{collection}/deltas")
def peer_sync_rag_deltas(
    collection: str,
    request: Request,
    since_seq: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """Return RAG oplog changes since ``since_seq`` along with current vectors for upserts."""
    _require_thick_fleet_sync_peer(request)
    col = (collection or "").strip()
    if not col.startswith("marvinos_"):
        raise HTTPException(status_code=400, detail="Only marvinos_* collections may sync")
    store = fleet_sync_state.SyncStateStore()
    ops = store.rag_ops_since(col, since_seq=since_seq, limit=max(1, min(int(limit), 200)))
    if not ops:
        return {"collection": col, "ops": [], "last_seq": int(since_seq)}

    # Collapse duplicate document_ids within the window, keeping latest op & seq
    latest_by_doc: dict[str, dict[str, Any]] = {}
    last_seq = int(since_seq)
    for item in ops:
        last_seq = max(last_seq, int(item["seq"]))
        latest_by_doc[str(item["document_id"])] = item

    hdrs = {"Content-Type": "application/json"}
    if LOCAL_QDRANT_KEY:
        hdrs["api-key"] = LOCAL_QDRANT_KEY

    out_ops: list[dict[str, Any]] = []
    with httpx.Client(timeout=60.0) as client:
        for doc_id, item in sorted(latest_by_doc.items(), key=lambda kv: int(kv[1]["seq"])):
            op_kind = str(item["op"])
            entry: dict[str, Any] = {
                "seq": int(item["seq"]),
                "op": op_kind,
                "document_id": doc_id,
            }
            if op_kind == "upsert":
                pts: list[dict[str, Any]] = []
                offset: Any = None
                while True:
                    body: dict[str, Any] = {
                        "filter": {"must": [{"key": "document_id", "match": {"value": doc_id}}]},
                        "limit": 128,
                        "with_payload": True,
                        "with_vector": True,
                    }
                    if offset is not None:
                        body["offset"] = offset
                    r = client.post(
                        f"{LOCAL_QDRANT}/collections/{col}/points/scroll",
                        headers=hdrs,
                        json=body,
                    )
                    if r.status_code != 200:
                        break
                    res = (r.json() or {}).get("result") or {}
                    batch = res.get("points") or []
                    pts.extend(batch)
                    offset = res.get("next_page_offset")
                    if offset is None or not batch:
                        break
                entry["points"] = pts
            out_ops.append(entry)
    return {"collection": col, "ops": out_ops, "last_seq": last_seq}


@app.get("/peer/sync/rag/{collection}/scroll")
def peer_sync_rag_scroll(
    collection: str,
    request: Request,
    offset: str | None = None,
    limit: int = 64,
) -> dict[str, Any]:
    """Paginated Qdrant scroll for non-destructive additive merge and large-collection bootstrap."""
    _require_thick_fleet_sync_peer(request)
    col = (collection or "").strip()
    if not col.startswith("marvinos_"):
        raise HTTPException(status_code=400, detail="Only marvinos_* collections may sync")
    lim = max(1, min(int(limit), 128))
    hdrs = {"Content-Type": "application/json"}
    if LOCAL_QDRANT_KEY:
        hdrs["api-key"] = LOCAL_QDRANT_KEY
    body: dict[str, Any] = {
        "limit": lim,
        "with_payload": True,
        "with_vector": True,
    }
    if offset is not None and offset != "":
        # Qdrant point IDs may be UUID strings or integers
        body["offset"] = int(offset) if offset.isdigit() else offset
    with httpx.Client(timeout=60.0) as client:
        r = client.post(
            f"{LOCAL_QDRANT}/collections/{col}/points/scroll",
            headers=hdrs,
            json=body,
        )
    if r.status_code == 404:
        return {"collection": col, "points": [], "next_offset": None}
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=r.text[:300])
    res = (r.json() or {}).get("result") or {}
    return {
        "collection": col,
        "points": res.get("points") or [],
        "next_offset": res.get("next_page_offset"),
        "rag_seq": fleet_sync_state.SyncStateStore().rag_watermark(col),
    }


@app.get("/peer/sync/rag/{collection}/snapshot")
async def peer_sync_rag_snapshot(collection: str, request: Request) -> Response:
    """Create and stream a native Qdrant collection snapshot, then delete the temp snapshot."""
    _require_thick_fleet_sync_peer(request)
    col = (collection or "").strip()
    if not col.startswith("marvinos_"):
        raise HTTPException(status_code=400, detail="Only marvinos_* collections may sync")
    hdrs = {"api-key": LOCAL_QDRANT_KEY} if LOCAL_QDRANT_KEY else {}
    snap_seq = fleet_sync_state.SyncStateStore().rag_watermark(col)

    client = httpx.AsyncClient(timeout=600.0)
    try:
        info_r = await client.get(f"{LOCAL_QDRANT}/collections/{col}", headers=hdrs)
        if info_r.status_code == 200:
            pts_cnt = int(((info_r.json() or {}).get("result") or {}).get("points_count") or 0)
            if pts_cnt > 50000:
                await client.aclose()
                raise HTTPException(
                    status_code=413,
                    detail="Collection exceeds 50,000-point snapshot cap; use incremental /scroll sync",
                )
        cr = await client.post(f"{LOCAL_QDRANT}/collections/{col}/snapshots", headers=hdrs)
        if cr.status_code != 200:
            await client.aclose()
            raise HTTPException(status_code=cr.status_code, detail=cr.text[:300])
        snap_name = str(((cr.json() or {}).get("result") or {}).get("name") or "")
        if not snap_name:
            await client.aclose()
            raise HTTPException(status_code=500, detail="Qdrant returned empty snapshot name")
        dl_hdrs = {**hdrs, "Accept-Encoding": "identity"}
        req = client.build_request(
            "GET", f"{LOCAL_QDRANT}/collections/{col}/snapshots/{snap_name}", headers=dl_hdrs
        )
        upstream = await client.send(req, stream=True)
    except HTTPException:
        raise
    except Exception as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"Qdrant snapshot failed: {exc}") from exc

    async def _stream():
        try:
            async for chunk in upstream.aiter_bytes(256 * 1024):
                yield chunk
        finally:
            await upstream.aclose()
            try:
                await client.delete(
                    f"{LOCAL_QDRANT}/collections/{col}/snapshots/{snap_name}", headers=hdrs
                )
            except Exception:
                pass
            await client.aclose()

    return StreamingResponse(
        _stream(),
        status_code=upstream.status_code,
        media_type="application/octet-stream",
        headers={
            "X-MarvinOS-Rag-Seq": str(snap_seq),
            "X-MarvinOS-Collection": col,
        },
    )


@app.get("/peer/fleet/search")
def peer_fleet_search(
    request: Request,
    q: str = "",
    limit: int = 25,
    user: str = "",
    exclude_node_id: str = "",
) -> dict[str, Any]:
    """Search local + all replicated SQLite DBs on this thick node (FTS5) for fleet search."""
    _authenticate_peer(request)
    query = (q or "").strip()
    if not query:
        return {"hits": []}
    lim = max(1, min(int(limit), 200))
    excl = fleet_sync_state.safe_id(exclude_node_id)
    user_clean = (user or "").strip()

    names_by_id: dict[str, str] = {}
    for m in fleet_roster.load_members(active_only=False):
        nid = str(m.get("node_id") or "")
        if nid:
            names_by_id[nid] = str(m.get("name") or nid)

    sources: list[tuple[str, str, Path]] = []
    me = _local_node_key()
    if me != excl and LOCAL_FSI_DB.is_file():
        sources.append((me, names_by_id.get(me) or socket.gethostname(), LOCAL_FSI_DB))
    for nid, rpath in fleet_sync_state.list_replica_dbs():
        if nid != excl:
            sources.append((nid, names_by_id.get(nid) or nid, rpath))

    hits: list[dict[str, Any]] = []
    for nid, hname, dbp in sources:
        try:
            r = FSIRepository(dbp)
            for rec, score in r.search_fts(query, limit=lim):
                if user_clean and path_is_foreign_home(rec.path, user_clean):
                    continue
                hits.append(
                    {
                        "id": rec.id,
                        "path": rec.path,
                        "filename": rec.filename,
                        "mime_type": rec.mime_type,
                        "size": rec.size,
                        "modified_time": rec.modified_time,
                        "document_date": getattr(rec, "document_date", None),
                        "summary": rec.summary,
                        "fact_card": getattr(rec, "fact_card", None),
                        "tags": json.loads(rec.tags) if rec.tags else None,
                        "content_type": rec.content_type,
                        "processing_status": rec.processing_status,
                        "sha256": rec.sha256,
                        "fts_score": score,
                        "host_id": nid,
                        "host_name": hname,
                    }
                )
        except Exception:
            continue
    hits.sort(key=lambda h: float(h.get("fts_score") or 0.0), reverse=True)
    return {"hits": hits[:lim]}


@app.api_route("/peer/whisper/{subpath:path}", methods=["GET", "POST", "HEAD"])
async def proxy_whisper(subpath: str, request: Request) -> Response:
    _authenticate_peer(request)
    return await _proxy(request, LOCAL_WHISPER, subpath, timeout=300.0, svc_counter="whisper")


@app.api_route("/peer/tts/{subpath:path}", methods=["GET", "POST", "HEAD"])
async def proxy_tts(subpath: str, request: Request) -> Response:
    _authenticate_peer(request)
    return await _proxy(request, LOCAL_TTS, subpath, timeout=120.0, svc_counter="tts")


if __name__ == "__main__":
    import sys

    from uvicorn import Config, Server

    from marvinos_common.peer_trust import (
        PeerTrustError,
        classical_kex_allowed,
        ensure_openssl_pq_conf_env,
        mlkem_groups_available,
        server_tls_context,
    )

    ensure_openssl_pq_conf_env()
    if not mlkem_groups_available() and classical_kex_allowed():
        print(
            "WARNING: MARVINOS_TLS_ALLOW_CLASSICAL_KEX=1 — starting without hybrid ML-KEM",
            flush=True,
        )
    try:
        ssl_ctx = server_tls_context(TLS_CERT_FILE, TLS_KEY_FILE, role="gateway")
    except PeerTrustError as exc:
        print(f"ERROR: {exc}", flush=True)
        sys.exit(1)
    except Exception as exc:
        print(f"ERROR: PQ TLS server context failed ({exc})", flush=True)
        sys.exit(1)

    config = Config(
        app,
        host=PEER_BIND,
        port=PEER_PORT,
        log_level="info",
        ssl_certfile=str(TLS_CERT_FILE),
        ssl_keyfile=str(TLS_KEY_FILE),
    )
    config.ssl = ssl_ctx
    Server(config).run()
