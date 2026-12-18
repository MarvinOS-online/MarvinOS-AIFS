"""MarvinOS Web Console — public HTTPS Chat + Files UI with Linux PAM auth.

Runs on every MarvinOS host (both full/provider and thin client).
Users sign in with the same Linux username/password used for console/SSH (PAM).
Every API request is proxied to local marvinos-file-api with the authenticated
user's real Linux UID and username (`X-MarvinOS-Uid`, `X-MarvinOS-User`), so
search results, Ask context, and file downloads enforce the exact same POSIX
permissions as the local desktop applications.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import ssl
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

_COMMON_ROOT = Path(__file__).resolve().parents[1] / "common"
if _COMMON_ROOT.is_dir() and str(_COMMON_ROOT) not in sys.path:
    sys.path.insert(0, str(_COMMON_ROOT))

from marvinos_common import fleet_roster, fleet_router  # noqa: E402
from marvinos_common.access import AccessPrincipal, principal_is_admin  # noqa: E402
from marvinos_common.local_auth import load_local_api_token  # noqa: E402
from marvinos_common.peercred import file_api_sock_path  # noqa: E402
from pam_auth import authenticate_pam

WEB_PORT = int(os.environ.get("MARVINOS_WEB_PORT", "8444"))
WEB_BIND = os.environ.get("MARVINOS_WEB_BIND", "0.0.0.0")
PAM_SERVICE = os.environ.get("MARVINOS_PAM_SERVICE", "login")
FILE_API_SOCK = (os.environ.get("MARVINOS_FILE_API_SOCK") or file_api_sock_path()).strip()
# Logical HTTP origin; transport is the Unix socket when FILE_API_SOCK exists.
FILE_API_URL = os.environ.get("FILE_API_URL", "http://localhost").rstrip("/")
WHISPER_URL = os.environ.get("MARVINOS_WHISPER_URL", "http://127.0.0.1:9000").rstrip("/")
TTS_URL = os.environ.get("MARVINOS_TTS_URL", "http://127.0.0.1:8000").rstrip("/")


def _file_api_client(timeout: float) -> httpx.AsyncClient:
    """httpx client that talks to File API over the Unix socket when available."""
    if FILE_API_SOCK and os.path.exists(FILE_API_SOCK):
        transport = httpx.AsyncHTTPTransport(uds=FILE_API_SOCK)
        return httpx.AsyncClient(transport=transport, timeout=timeout)
    return httpx.AsyncClient(timeout=timeout)
def _resolve_peer_token() -> str:
    try:
        from marvinos_common import secrets_store

        return secrets_store.resolve_token(
            inline=os.environ.get("MARVINOS_PEER_TOKEN"),
            token_file=os.environ.get("MARVINOS_PEER_TOKEN_FILE"),
            secret_name="peer-primary.token",
        )
    except Exception:
        return os.environ.get("MARVINOS_PEER_TOKEN", "").strip()


PEER_TOKEN = _resolve_peer_token()
PEER_URL = os.environ.get("MARVINOS_PEER_URL", "").strip().rstrip("/")
HOST_MODE = os.environ.get("MARVINOS_MODE", "full").strip() or "full"
_LOCAL_API_TOKEN = load_local_api_token()

TLS_CERT_FILE = Path(os.environ.get("MARVINOS_WEB_TLS_CERT", "/etc/marvinos/web-tls/cert.pem"))
TLS_KEY_FILE = Path(os.environ.get("MARVINOS_WEB_TLS_KEY", "/etc/marvinos/web-tls/key.pem"))
SESSION_KEY_FILE = Path(os.environ.get("MARVINOS_WEB_SESSION_KEY", "/etc/marvinos/web-session.key"))
SESSION_COOKIE = "marvinos_session"
SESSION_TTL_SECONDS = int(os.environ.get("MARVINOS_WEB_SESSION_TTL", str(12 * 3600)))

STATIC_DIR = Path(__file__).resolve().parent / "static"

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
        "cookie",
    }
)

_FAIL_LOCK = threading.Lock()
_FAILED_LOGINS: dict[str, list[float]] = {}
_MAX_FAILS_WINDOW = 10
_FAIL_WINDOW_SECONDS = 300.0


def _load_or_create_secret() -> bytes:
    try:
        if SESSION_KEY_FILE.is_file():
            raw = SESSION_KEY_FILE.read_bytes().strip()
            if len(raw) >= 32:
                return raw
        SESSION_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        secret = secrets.token_hex(32).encode("ascii")
        SESSION_KEY_FILE.write_bytes(secret)
        os.chmod(SESSION_KEY_FILE, 0o600)
        return secret
    except OSError:
        return secrets.token_hex(32).encode("ascii")


_SESSION_SECRET = _load_or_create_secret()


def _sign_session(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = hmac.new(_SESSION_SECRET, b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_session(cookie_val: str | None) -> dict[str, Any] | None:
    if not cookie_val or "." not in cookie_val:
        return None
    b64, sig = cookie_val.rsplit(".", 1)
    expected = hmac.new(_SESSION_SECRET, b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")))
        if not isinstance(data, dict):
            return None
        if float(data.get("exp") or 0) < time.time():
            return None
        if not data.get("user") or data.get("uid") is None:
            return None
        return data
    except Exception:
        return None


def _require_session(request: Request) -> dict[str, Any]:
    sess = _verify_session(request.cookies.get(SESSION_COOKIE))
    if not sess:
        raise HTTPException(status_code=401, detail="Authentication required")
    return sess


def _check_rate_limit(client_ip: str) -> None:
    now = time.time()
    with _FAIL_LOCK:
        hits = [t for t in _FAILED_LOGINS.get(client_ip, []) if now - t < _FAIL_WINDOW_SECONDS]
        _FAILED_LOGINS[client_ip] = hits
        if len(hits) >= _MAX_FAILS_WINDOW:
            raise HTTPException(
                status_code=429,
                detail="Too many failed login attempts. Try again in a few minutes.",
            )


def _record_login_failure(client_ip: str) -> None:
    now = time.time()
    with _FAIL_LOCK:
        hits = [t for t in _FAILED_LOGINS.get(client_ip, []) if now - t < _FAIL_WINDOW_SECONDS]
        hits.append(now)
        _FAILED_LOGINS[client_ip] = hits


def _clear_login_failures(client_ip: str) -> None:
    with _FAIL_LOCK:
        _FAILED_LOGINS.pop(client_ip, None)


class LoginRequest(BaseModel):
    username: str
    password: str


app = FastAPI(title="MarvinOS Web Console")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html; charset=utf-8")


@app.get("/working.mp3")
def working_sound() -> FileResponse:
    path = STATIC_DIR / "working.mp3"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="working sound missing")
    return FileResponse(path, media_type="audio/mpeg")


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "hostname": socket.gethostname(), "mode": HOST_MODE}


@app.get("/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    sess = _verify_session(request.cookies.get(SESSION_COOKIE))
    return {
        "authenticated": bool(sess),
        "user": sess.get("user") if sess else None,
        "uid": sess.get("uid") if sess else None,
        "hostname": socket.gethostname(),
        "fqdn": socket.getfqdn(),
        "mode": HOST_MODE,
    }


@app.post("/auth/login")
def auth_login(req: LoginRequest, request: Request) -> Response:
    client_ip = (request.client.host if request.client else "") or "unknown"
    _check_rate_limit(client_ip)
    user = authenticate_pam(req.username, req.password, service=PAM_SERVICE)
    if not user:
        _record_login_failure(client_ip)
        raise HTTPException(status_code=401, detail="Invalid username or password")
    _clear_login_failures(client_ip)
    token = _sign_session(
        {
            "user": user.username,
            "uid": user.uid,
            "gid": user.gid,
            "exp": int(time.time()) + SESSION_TTL_SECONDS,
        }
    )
    resp = JSONResponse(
        {
            "authenticated": True,
            "user": user.username,
            "uid": user.uid,
            "hostname": socket.gethostname(),
            "mode": HOST_MODE,
        }
    )
    resp.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )
    return resp


@app.post("/auth/logout")
def auth_logout() -> Response:
    resp = JSONResponse({"authenticated": False})
    resp.delete_cookie(key=SESSION_COOKIE, path="/")
    return resp


async def _proxy_to(
    request: Request,
    upstream_base: str,
    subpath: str,
    *,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 600.0,
    verify_tls: bool | str | ssl.SSLContext = True,
) -> Response:
    url = f"{upstream_base}/{subpath.lstrip('/')}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _HOP_BY_HOP
        and not k.lower().startswith("x-marvinos-")
        and k.lower() != "authorization"
    }
    if extra_headers:
        headers.update(extra_headers)
    body = await request.body()

    # File API is local UDS; other upstreams (peer) still use verify_tls.
    if upstream_base.rstrip("/") == FILE_API_URL.rstrip("/") or (
        FILE_API_SOCK and os.path.exists(FILE_API_SOCK) and "localhost" in upstream_base
    ):
        client = _file_api_client(timeout)
    else:
        client = httpx.AsyncClient(timeout=timeout, verify=verify_tls)
    req = client.build_request(request.method, url, headers=headers, content=body)
    try:
        upstream = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"Upstream unavailable: {exc}") from exc

    resp_headers = {
        k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_BY_HOP
    }

    async def _stream():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        _stream(),
        status_code=upstream.status_code,
        headers=resp_headers,
        media_type=upstream.headers.get("content-type"),
    )


def _file_api_identity_headers(sess: dict[str, Any]) -> dict[str, str]:
    headers = {
        "X-MarvinOS-Uid": str(sess["uid"]),
        "X-MarvinOS-User": str(sess["user"]),
    }
    if _LOCAL_API_TOKEN:
        headers["X-MarvinOS-Token"] = _LOCAL_API_TOKEN
    return headers


def _session_principal(sess: dict[str, Any]) -> AccessPrincipal | None:
    try:
        uid = int(sess.get("uid"))
    except (TypeError, ValueError):
        return None
    return AccessPrincipal.resolve(uid=uid, username=str(sess.get("user") or "") or None)


@app.api_route(
    "/api/file-api/{subpath:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD"],
)
async def proxy_file_api(subpath: str, request: Request) -> Response:
    sess = _require_session(request)
    path = "/" + subpath.lstrip("/")
    if path.startswith("/ops/") or path in {
        "/system/ops-insights",
        "/system/ops-log-health",
        "/system/ops-log-health/clear",
        "/system/logs",
        "/system/drive-health",
        "/system/drive-health/silence",
        "/system/drive-health/silence-all",
    }:
        if not principal_is_admin(_session_principal(sess)):
            raise HTTPException(
                status_code=403,
                detail="Administrator privileges required (root or sudo/marvinos-admin)",
            )
    return await _proxy_to(
        request,
        FILE_API_URL,
        subpath,
        extra_headers=_file_api_identity_headers(sess),
        timeout=600.0,
    )


@app.get("/api/open-by-path")
async def open_by_path(
    request: Request,
    path: str = Query(..., min_length=1),
) -> Response:
    """Resolve a path under the logged-in user's permissions and open its content."""
    sess = _require_session(request)
    headers = _file_api_identity_headers(sess)
    async with _file_api_client(20.0) as client:
        r = await client.get(
            f"{FILE_API_URL}/files/by-path",
            params={"path": path},
            headers=headers,
        )
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=r.text[:300])
    data = r.json()
    fid = data.get("id")
    if not fid:
        raise HTTPException(status_code=404, detail="File not found")
    return RedirectResponse(url=f"/api/file-api/files/{quote(str(fid))}/content")


def _peer_auth_headers(base_url: str) -> tuple[dict[str, str], bool | str | ssl.SSLContext]:
    headers: dict[str, str] = {}
    verify: bool | str | ssl.SSLContext = True
    if base_url.lower().startswith("https://"):
        verify = fleet_roster.peer_ssl_verify(base_url)
    if PEER_TOKEN and (
        "/peer/" in base_url or (PEER_URL and base_url.startswith(PEER_URL))
    ):
        headers["Authorization"] = f"Bearer {PEER_TOKEN}"
    return headers, verify


async def _proxy_ranked_service(
    service: str,
    local_url: str,
    subpath: str,
    request: Request,
    *,
    timeout: float,
) -> Response:
    body = await request.body()
    base_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _HOP_BY_HOP
        and not k.lower().startswith("x-marvinos-")
        and k.lower() != "authorization"
    }
    targets = fleet_router.rank_endpoints(service, local_url=local_url)
    if not targets:
        hdrs, verify = _peer_auth_headers(local_url)
        return await _proxy_to(
            request, local_url, subpath, extra_headers=hdrs, timeout=timeout, verify_tls=verify
        )

    last_exc: Exception | None = None
    for ep in targets:
        url = f"{ep.url.rstrip('/')}/{subpath.lstrip('/')}"
        if request.url.query:
            url = f"{url}?{request.url.query}"
        headers = {**base_headers, **ep.headers}
        client = httpx.AsyncClient(timeout=timeout, verify=ep.verify_tls)
        req = client.build_request(request.method, url, headers=headers, content=body)
        try:
            upstream = await client.send(req, stream=True)
        except httpx.HTTPError as exc:
            await client.aclose()
            fleet_router.mark_failed(ep.url)
            last_exc = exc
            continue
        if upstream.status_code >= 502:
            await upstream.aclose()
            await client.aclose()
            fleet_router.mark_failed(ep.url)
            last_exc = RuntimeError(f"{ep.name}: HTTP {upstream.status_code}")
            continue
        fleet_router.mark_healthy(ep.url)
        resp_headers = {
            k: v for k, v in upstream.headers.items() if k.lower() not in _HOP_BY_HOP
        }

        async def _stream(up=upstream, cl=client):
            try:
                async for chunk in up.aiter_bytes():
                    yield chunk
            finally:
                await up.aclose()
                await cl.aclose()

        return StreamingResponse(
            _stream(),
            status_code=upstream.status_code,
            headers=resp_headers,
            media_type=upstream.headers.get("content-type"),
        )
    raise HTTPException(status_code=502, detail=f"All {service} providers unavailable: {last_exc}")


@app.api_route("/api/whisper/{subpath:path}", methods=["GET", "POST"])
async def proxy_whisper(subpath: str, request: Request) -> Response:
    _require_session(request)
    return await _proxy_ranked_service("whisper", WHISPER_URL, subpath, request, timeout=300.0)


@app.api_route("/api/tts/{subpath:path}", methods=["GET", "POST"])
async def proxy_tts(subpath: str, request: Request) -> Response:
    _require_session(request)
    return await _proxy_ranked_service("tts", TTS_URL, subpath, request, timeout=120.0)


class _TokenQueryRedactor(logging.Filter):
    """Strip marvinos_token= values from uvicorn access logs (Referer/query leak)."""

    _re = re.compile(r"([?&]marvinos_token=)[^&\s\"]+", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str) and "marvinos_token=" in record.msg.lower():
                record.msg = self._re.sub(r"\1REDACTED", record.msg)
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {
                        k: (
                            self._re.sub(r"\1REDACTED", v)
                            if isinstance(v, str) and "marvinos_token=" in v.lower()
                            else v
                        )
                        for k, v in record.args.items()
                    }
                elif isinstance(record.args, tuple):
                    record.args = tuple(
                        self._re.sub(r"\1REDACTED", a)
                        if isinstance(a, str) and "marvinos_token=" in a.lower()
                        else a
                        for a in record.args
                    )
        except Exception:
            pass
        return True


logging.getLogger("uvicorn.access").addFilter(_TokenQueryRedactor())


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
        ssl_ctx = server_tls_context(TLS_CERT_FILE, TLS_KEY_FILE, role="web")
    except PeerTrustError as exc:
        print(f"ERROR: {exc}", flush=True)
        sys.exit(1)
    except Exception as exc:
        print(f"ERROR: PQ TLS server context failed ({exc})", flush=True)
        sys.exit(1)

    config = Config(
        app,
        host=WEB_BIND,
        port=WEB_PORT,
        log_level="info",
        ssl_certfile=str(TLS_CERT_FILE),
        ssl_keyfile=str(TLS_KEY_FILE),
    )
    config.ssl = ssl_ctx
    Server(config).run()
