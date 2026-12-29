from __future__ import annotations

import hashlib
import json
import os
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx


# Kept short and product-agnostic so indexing never inherits a brand persona.
_INDEX_SYSTEM = (
    "You are a stateless local file analyst. "
    "You have no memory of previous documents or conversations. "
    "Never invent product, brand, project, or system names that are not present "
    "in the current prompt."
)

# Force every layer onto GPU. Ollama otherwise silently splits into RAM/CPU when
# VRAM is tight (painfully slow Ask). 999 = "all layers"; if the model cannot
# fit, the runner fails instead of spilling. Override with MARVINOS_OLLAMA_NUM_GPU
# (empty/"auto" = leave to Ollama; 0 = CPU). Skipped when MARVINOS_FORCE_DEVICE=cpu.
_DEFAULT_NUM_GPU = 999


def _gpu_only_num_gpu() -> int | None:
    if (os.environ.get("MARVINOS_FORCE_DEVICE") or "").strip().lower() == "cpu":
        return None
    raw = (os.environ.get("MARVINOS_OLLAMA_NUM_GPU") or "").strip().lower()
    if raw in {"", "default"}:
        return _DEFAULT_NUM_GPU
    if raw in {"auto", "off", "none"}:
        return None
    try:
        return int(raw)
    except ValueError:
        return _DEFAULT_NUM_GPU


def merge_inference_options(options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge caller options with GPU-only defaults (caller wins on explicit keys)."""
    merged: dict[str, Any] = dict(options or {})
    if "num_gpu" not in merged:
        num_gpu = _gpu_only_num_gpu()
        if num_gpu is not None:
            merged["num_gpu"] = num_gpu
    return merged

MAX_EXTRA_OLLAMA_URLS = 5
# Linked fleet hosts (peer-links.json) are counted separately from manual servers.
MAX_FLEET_LINKS = 8

# Per-host SSL contexts for LAN HTTPS: trust the presented leaf (self-signed OK)
# while still enforcing not-expired via OpenSSL CERT_REQUIRED against that leaf.
_lan_https_ctx_lock = threading.Lock()
_lan_https_ctx_by_netloc: dict[str, ssl.SSLContext] = {}
_lan_https_der_by_netloc: dict[str, bytes] = {}
_attestation_ok_until: dict[str, float] = {}
_attestation_lock = threading.Lock()
_ATTESTATION_TTL_SEC = 60.0


def normalize_ollama_url(url: str) -> str:
    value = (url or "").strip().rstrip("/")
    if not value:
        return ""
    if "://" not in value:
        value = f"http://{value}"
    return value.rstrip("/")


def is_loopback_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def dedupe_ollama_urls(urls: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in urls:
        value = normalize_ollama_url(str(raw))
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def _fetch_peer_cert_der(url: str, *, timeout: float = 10.0) -> bytes:
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        raise ssl.SSLError(f"invalid https url: {url}")
    port = int(parsed.port or 443)
    raw = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    raw.check_hostname = False
    raw.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with raw.wrap_socket(sock, server_hostname=host) as ssock:
            der = ssock.getpeercert(binary_form=True)
    if not der:
        raise ssl.SSLError(f"peer at {host}:{port} presented no certificate")
    return der


def _cert_not_after_utc(der: bytes) -> datetime:
    """Parse leaf notAfter using openssl (always present on MarvinOS hosts)."""
    try:
        out = subprocess.check_output(
            ["openssl", "x509", "-inform", "DER", "-noout", "-enddate"],
            input=der,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ssl.SSLError(f"unable to parse peer certificate dates: {exc}") from exc
    line = out.decode("utf-8", "replace").strip()
    if not line.lower().startswith("notafter="):
        raise ssl.SSLError(f"unexpected openssl enddate output: {line!r}")
    raw = line.split("=", 1)[1].strip()
    # e.g. Nov 18 12:00:00 2027 GMT
    try:
        return datetime.strptime(raw, "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=timezone.utc
        )
    except ValueError as exc:
        raise ssl.SSLError(f"unparseable certificate notAfter={raw!r}") from exc


def assert_cert_not_expired(der: bytes, *, now: datetime | None = None) -> None:
    not_after = _cert_not_after_utc(der)
    current = now or datetime.now(timezone.utc)
    if current > not_after:
        raise ssl.SSLCertVerificationError(
            f"certificate expired on {not_after.isoformat()}"
        )


def lan_https_ssl_context(
    url: str,
    *,
    refresh: bool = False,
    enforce_expiry: bool = False,
    expected_sha256: str | None = None,
) -> ssl.SSLContext:
    """SSL context for remote HTTPS (self-signed / private CA OK).

    First contact is TOFU (fetch leaf with verification off), then pin that leaf
    with ``CERT_REQUIRED`` for all subsequent TLS handshakes to the same netloc.
    Never returns a "verify disabled" mode — authenticity is the pinned leaf.
    When ``expected_sha256`` is set, the fetched leaf must match (join/link pin).
    Expiry checks are off by default (``enforce_expiry=False``); callers can opt in.
    """
    parsed = urlparse(url)
    netloc = (parsed.netloc or "").lower()
    if not netloc or (parsed.scheme or "").lower() != "https":
        raise ValueError(f"lan_https_ssl_context requires https URL, got {url!r}")
    want_fp = (expected_sha256 or "").strip().lower().replace(":", "")
    cache_key = f"{netloc}|expiry={int(enforce_expiry)}|fp={want_fp[:16]}"
    with _lan_https_ctx_lock:
        if not refresh and cache_key in _lan_https_ctx_by_netloc:
            return _lan_https_ctx_by_netloc[cache_key]
        prior_der = _lan_https_der_by_netloc.get(netloc)
        der = _fetch_peer_cert_der(url)
        got_fp = hashlib.sha256(der).hexdigest()
        if want_fp and want_fp != got_fp:
            raise ssl.SSLCertVerificationError(
                f"LAN HTTPS certificate fingerprint mismatch for {netloc}: "
                f"got {got_fp}, expected {want_fp}"
            )
        if prior_der is not None and der != prior_der:
            # refresh_tls after a handshake error must not TOFU a replacement leaf
            # (classic MitM: RST → new cert → re-pin). Require the same DER.
            raise ssl.SSLCertVerificationError(
                f"LAN HTTPS certificate changed for {netloc}: "
                f"pinned {hashlib.sha256(prior_der).hexdigest()[:16]}…, "
                f"got {got_fp[:16]}… "
                "(clear the pin only by restarting the service / clearing the TLS cache)"
            )
        if enforce_expiry:
            assert_cert_not_expired(der)
        # Always pin the leaf we just observed. CERT_NONE here previously accepted
        # any later cert (MitM after TOFU). Hostname checks stay off for IP SANs /
        # self-signed LAN workers; authenticity is the pinned leaf only.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(der))
        # Fleet LLMWorker mTLS client cert (issued by marvinos-peer llmworker).
        try:
            from marvinos_common.llmworker import client_cert_paths

            paths = client_cert_paths()
            if paths is not None:
                cert, key, _ca = paths
                ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
        except Exception:
            pass
        try:
            from marvinos_common.peer_trust import apply_pq_tls_groups

            apply_pq_tls_groups(ctx)
        except Exception:
            pass
        _lan_https_ctx_by_netloc[cache_key] = ctx
        # Keep legacy netloc key for cache clears.
        _lan_https_ctx_by_netloc[netloc] = ctx
        _lan_https_der_by_netloc[netloc] = der
        return ctx


def clear_lan_https_ssl_cache(url: str | None = None) -> None:
    with _lan_https_ctx_lock:
        if url is None:
            _lan_https_ctx_by_netloc.clear()
            _lan_https_der_by_netloc.clear()
            return
        netloc = (urlparse(url).netloc or "").lower()
        for key in list(_lan_https_ctx_by_netloc):
            if key == netloc or key.startswith(f"{netloc}|"):
                _lan_https_ctx_by_netloc.pop(key, None)
        _lan_https_der_by_netloc.pop(netloc, None)


class PeerRateLimited(RuntimeError):
    """Provider fair-share rejected this request (HTTP 429). Requeue and try later."""

    def __init__(self, message: str, *, retry_after: float = 5.0):
        super().__init__(message)
        self.retry_after = max(1.0, float(retry_after))


class OllamaClient:
    def __init__(
        self,
        base_url: str,
        timeout: float = 120.0,
        *,
        insecure: bool | None = None,
        role: str | None = None,
        priority: str = "batch",
    ):
        self.base_url = normalize_ollama_url(base_url) or "http://127.0.0.1:11434"
        self.timeout = timeout
        # Default: verify TLS for HTTPS. Callers may opt into insecure=True for
        # lab/self-signed remotes that are not fleet-pinned.
        if insecure is None:
            self.insecure = False
        else:
            self.insecure = bool(insecure)
        self._insecure_explicit = insecure is not None
        self.role = (role or "").strip().lower() or None
        self.priority = (priority or "batch").strip().lower() or "batch"
        self._http_fallback_tried = False

    def _verify(self, *, refresh_tls: bool = False) -> bool | ssl.SSLContext:
        if not self.base_url.lower().startswith("https://"):
            return True
        if not self.insecure and is_loopback_url(self.base_url):
            return True
        if not self._insecure_explicit and "/peer/" in self.base_url:
            try:
                from marvinos_common import fleet_roster

                ctx = fleet_roster.peer_ssl_verify(self.base_url)
                if isinstance(ctx, ssl.SSLContext):
                    return ctx
            except Exception:
                pass
        if self.insecure:
            # Fully disable verification — do not pin/expiry-check the leaf.
            return False
        return lan_https_ssl_context(
            self.base_url, enforce_expiry=True, refresh=refresh_tls
        )

    def _http(
        self,
        timeout: float | None = None,
        *,
        refresh_tls: bool = False,
        role: str | None = None,
        priority: str | None = None,
    ) -> httpx.Client:
        if refresh_tls and self.base_url.lower().startswith("https://"):
            # Drop only the SSLContext objects so lan_https_ssl_context(refresh=True)
            # re-fetches — but keep the pinned DER so a MitM cannot replace the leaf.
            parsed = urlparse(self.base_url)
            netloc = (parsed.netloc or "").lower()
            with _lan_https_ctx_lock:
                for key in list(_lan_https_ctx_by_netloc):
                    if key == netloc or key.startswith(f"{netloc}|"):
                        _lan_https_ctx_by_netloc.pop(key, None)
        verify = self._verify(refresh_tls=refresh_tls)
        headers: dict[str, str] = {}
        # Each Fleet Group gateway uses this host's fleet token.
        from marvinos_common.peer_links import token_for_url

        peer_token = token_for_url(self.base_url)
        if not peer_token and "/peer/" in self.base_url:
            try:
                from marvinos_common import fleet_roster

                peer_token = fleet_roster.my_fleet_token()
            except Exception:
                peer_token = ""
        if peer_token:
            headers["Authorization"] = f"Bearer {peer_token}"
        use_role = (role or self.role or "").strip().lower()
        use_priority = (priority or self.priority or "batch").strip().lower()
        if use_role:
            headers["X-MarvinOS-Role"] = use_role
        if use_priority:
            headers["X-MarvinOS-Priority"] = use_priority
        # Optional mTLS client cert for direct LLMWorker HTTPS (not peer/ollama path).
        cert = None
        if self.base_url.lower().startswith("https://") and "/peer/" not in self.base_url:
            try:
                from marvinos_common.llmworker import client_cert_paths

                paths = client_cert_paths()
                if paths is not None:
                    cert = (str(paths[0]), str(paths[1]))
            except Exception:
                cert = None
        return httpx.Client(
            timeout=self.timeout if timeout is None else timeout,
            verify=verify,
            headers=headers or None,
            cert=cert,
        )

    @staticmethod
    def _is_wrong_version_number(exc: BaseException) -> bool:
        text = f"{type(exc).__name__}: {exc}".lower()
        return "wrong_version_number" in text or "wrong version number" in text

    @staticmethod
    def _raise_for_status(resp: httpx.Response) -> None:
        if resp.status_code == 429:
            retry_raw = resp.headers.get("retry-after") or "5"
            try:
                retry_after = float(retry_raw)
            except ValueError:
                retry_after = 5.0
            detail = ""
            try:
                body = resp.json()
                detail = str(body.get("detail") or body)[:300]
            except Exception:
                detail = (resp.text or "")[:300]
            raise PeerRateLimited(
                detail or "peer fair-share limit reached",
                retry_after=retry_after,
            )
        resp.raise_for_status()

    def _endpoint_trust_flags(self) -> tuple[bool, bool]:
        """Return (mtls, require_attestation) for this base_url.

        HTTPS :11443 defaults both on (LLMWorker). Explicit false opts out.
        """
        default = ":11443" in self.base_url
        try:
            from marvinos_common.config import get_settings

            path = get_settings().ollama_endpoints_path()
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return (default, default)
        want = self.base_url.rstrip("/").lower()
        for item in raw.get("endpoints") or raw.get("extras") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").rstrip("/").lower()
            if url != want:
                continue
            if "mtls" in item:
                mtls = bool(item.get("mtls"))
            else:
                mtls = default
            if "require_attestation" in item:
                require_att = bool(item.get("require_attestation"))
            elif "mtls" in item:
                require_att = bool(item.get("mtls"))
            else:
                require_att = default
            return (mtls, require_att)
        return (default, default)

    def _endpoint_requires_attestation(self) -> bool:
        """True when this URL must pass /fleet/attestation before use."""
        return self._endpoint_trust_flags()[1]

    def _ensure_attestation(self) -> None:
        """Fail closed for LLMWorker remotes that are not fleet-trusted.

        Never send work to a remote that requires mTLS/attestation when client
        certs are missing or attestation is not status=ok.
        """
        if not self.base_url.lower().startswith("https://"):
            return
        if "/peer/" in self.base_url or is_loopback_url(self.base_url):
            return
        mtls, require_att = self._endpoint_trust_flags()
        if not mtls and not require_att:
            return
        netloc = (urlparse(self.base_url).netloc or "").lower()
        try:
            from marvinos_common.llmworker import check_worker_attestation, client_cert_paths
        except Exception as exc:
            raise RuntimeError(
                f"LLMWorker trust helpers unavailable; refusing {netloc}: {exc}"
            ) from exc
        if client_cert_paths() is None:
            raise RuntimeError(
                f"LLMWorker client certs missing; refusing untrusted remote {netloc} "
                "(run: sudo marvinos-peer llmworker issue-client)"
            )
        if not require_att:
            return
        now = time.monotonic()
        with _attestation_lock:
            until = _attestation_ok_until.get(netloc, 0.0)
            if until > now:
                return
        try:
            verify = self._verify()
            check_worker_attestation(self.base_url, timeout=5.0, verify=verify)
        except Exception as exc:
            raise RuntimeError(
                f"LLMWorker attestation failed for {netloc}: {exc}"
            ) from exc
        with _attestation_lock:
            _attestation_ok_until[netloc] = time.monotonic() + _ATTESTATION_TTL_SEC

    def _targets_this_host_gpu(self) -> bool:
        if is_loopback_url(self.base_url):
            return True
        try:
            host = (urlparse(self.base_url).hostname or "").lower()
        except Exception:
            return False
        if not host:
            return False
        names = {"localhost", socket.gethostname().lower(), socket.getfqdn().lower()}
        if host in names:
            return True
        try:
            local_ips = {
                item[4][0]
                for item in socket.getaddrinfo(socket.gethostname(), None)
                if item and item[4]
            }
        except OSError:
            return False
        return host in local_ips

    def _await_local_gpu_session(self) -> None:
        """Pause this host's Ollama GPU calls while another app holds the session."""
        if not self._targets_this_host_gpu():
            return
        try:
            from marvinos_common.gpu_session import wait_until_allowed

            wait_until_allowed()
        except Exception:
            return

    def _offload_parked(
        self,
        method: str,
        path: str,
        *,
        timeout: float | None,
        role: str | None,
        priority: str | None,
        **kwargs: Any,
    ) -> httpx.Response | None:
        """Send work for a parked local endpoint to a fleet peer."""
        from marvinos_common import gpu_park

        state = gpu_park.parked_for(self.base_url)
        if state is None:
            return None
        use_priority = (priority or self.priority or "batch").strip().lower()
        if use_priority == "batch":
            while gpu_park.parked_for(self.base_url) is not None:
                time.sleep(1.0)
            return None
        body = kwargs.get("json") if isinstance(kwargs.get("json"), dict) else {}
        model = str(body.get("model") or "")
        if body.get("keep_alive") == "45s":
            kwargs = {**kwargs, "json": {**body, "keep_alive": "15m"}}
        for target in gpu_park.offload_targets(state, model):
            peer = OllamaClient(target, timeout=self.timeout, role=role or self.role, priority=use_priority)
            try:
                resp = peer._request(method, path, timeout=timeout, role=role, priority=use_priority, **kwargs)
            except Exception:
                continue
            if resp.status_code < 400:
                return resp
        gpu_park.request_release(f"no peer could serve {model or 'this request'}")
        if not gpu_park.wait_cleared(self.base_url, max(float(timeout or self.timeout), 120.0)):
            raise PeerRateLimited("This GPU is holding a deep-thinking model", retry_after=10.0)
        return None

    def _request(
        self,
        method: str,
        path: str,
        *,
        role: str | None = None,
        priority: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """HTTP call with TLS refresh / HTTP fallback for mislabeled https:// URLs."""
        timeout = kwargs.pop("timeout", None)
        if path not in {"/healthz", "/fleet/attestation"}:
            self._ensure_attestation()
        if path in {"/api/generate", "/api/chat", "/api/embeddings", "/api/embed"}:
            if is_loopback_url(self.base_url):
                moved = self._offload_parked(method, path, timeout=timeout, role=role, priority=priority, **kwargs)
                if moved is not None:
                    return moved
            self._await_local_gpu_session()
        try:
            with self._http(
                timeout=timeout, role=role, priority=priority
            ) as client:
                return getattr(client, method)(f"{self.base_url}{path}", **kwargs)
        except (ssl.SSLError, httpx.ConnectError, httpx.TransportError) as exc:
            if not self.base_url.lower().startswith("https://"):
                raise
            # Optional plain-HTTP fallback for mislabeled https:// URLs. Disabled by
            # default — silent downgrade was a MitM risk on remote workers.
            allow_http_fallback = (
                self.insecure
                and os.environ.get("MARVINOS_ALLOW_HTTP_DOWNGRADE", "").strip().lower()
                in {"1", "true", "yes", "on"}
            )
            if (
                allow_http_fallback
                and self._is_wrong_version_number(exc)
                and not self._http_fallback_tried
            ):
                self._http_fallback_tried = True
                http_url = "http://" + self.base_url[len("https://") :]
                self.base_url = http_url
                clear_lan_https_ssl_cache()
                with self._http(
                    timeout=timeout, role=role, priority=priority
                ) as client:
                    return getattr(client, method)(f"{self.base_url}{path}", **kwargs)
            # Cert rotated or first cached leaf mismatch — rebuild trust once.
            try:
                with self._http(
                    timeout=timeout,
                    refresh_tls=True,
                    role=role,
                    priority=priority,
                ) as client:
                    return getattr(client, method)(f"{self.base_url}{path}", **kwargs)
            except Exception:
                raise exc from None

    def generate(
        self,
        model: str,
        prompt: str,
        options: dict[str, Any] | None = None,
        *,
        system: str | None = None,
        isolate: bool = False,
        role: str | None = None,
        priority: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            # Never continue a prior /api/generate context window.
            "context": [],
            # Indexing should not pin large models in VRAM and shove chat onto CPU.
            "keep_alive": "45s" if isolate else "15m",
            # Thinking models otherwise spend the token budget in "thinking"
            # and leave "response" empty.
            "think": False,
        }
        if isolate:
            payload["system"] = system or _INDEX_SYSTEM
        elif system:
            payload["system"] = system
        payload["options"] = merge_inference_options(options)
        resp = self._request(
            "post",
            "/api/generate",
            json=payload,
            role=role or self.role or "text",
            priority=priority or self.priority,
        )
        self._raise_for_status(resp)
        data = resp.json()
        text = str(data.get("response", "") or "").strip()
        if not text:
            text = str(data.get("thinking", "") or "").strip()
        return text

    def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        options: dict[str, Any] | None = None,
        *,
        keep_alive: str = "15m",
        role: str | None = None,
        priority: str | None = None,
    ) -> dict[str, Any]:
        """Multi-turn chat. Returns the engine JSON body."""
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            # Thinking models otherwise return empty content with reasoning in "thinking".
            "think": False,
            "keep_alive": keep_alive or "15m",
            "options": merge_inference_options(options),
        }
        resp = self._request(
            "post",
            "/api/chat",
            json=payload,
            role=role or self.role or "text",
            priority=priority or self.priority,
        )
        self._raise_for_status(resp)
        data = resp.json()
        if not isinstance(data, dict):
            return {}
        msg = data.get("message")
        if isinstance(msg, dict):
            content = str(msg.get("content") or "").strip()
            if not content:
                content = str(msg.get("thinking") or data.get("response") or "").strip()
                if content:
                    filled = dict(msg)
                    filled["content"] = content
                    data = dict(data)
                    data["message"] = filled
        return data

    def list_models(self) -> list[str]:
        try:
            resp = self._request("get", "/api/tags", timeout=5.0)
            self._raise_for_status(resp)
            data = resp.json()
        except Exception:
            return []
        names: list[str] = []
        for item in data.get("models") or []:
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("model") or "").strip()
                if name:
                    names.append(name)
        return names

    def chat_with_images(
        self,
        model: str,
        prompt: str,
        images: list[str],
        options: dict[str, Any] | None = None,
        *,
        system: str | None = None,
        isolate: bool = True,
        think: bool = False,
        format: str | dict[str, Any] | None = None,
        role: str | None = None,
        priority: str | None = None,
    ) -> str:
        """Multimodal chat. ``images`` are base64 strings (no data-URI prefix)."""
        message: dict[str, Any] = {"role": "user", "content": prompt}
        if images:
            message["images"] = images
        # Keep VL resident across description/tags/objects and between images.
        # Local sticky clients used to be capped at 300s timeout, which forced the
        # old ">= 600 → 30m else 45s" branch into a 45s unload — so the 1080 sat
        # on a tiny text model while vision jobs looked "busy".
        if isolate and self.timeout >= 300:
            keep_alive = "30m"
        elif isolate:
            keep_alive = "5m"
        else:
            keep_alive = "15m"
        payload: dict[str, Any] = {
            "model": model,
            "messages": [message],
            "stream": False,
            # Qwen3-VL otherwise often returns empty content with reasoning in "thinking".
            "think": think,
            "keep_alive": keep_alive,
        }
        if format is not None:
            payload["format"] = format
        if isolate:
            payload["messages"] = [
                {"role": "system", "content": system or _INDEX_SYSTEM},
                message,
            ]
        elif system:
            payload["messages"] = [
                {"role": "system", "content": system},
                message,
            ]
        payload["options"] = merge_inference_options(options)
        # Honor the client timeout fully (vision often sets 15–30 min for CPU hosts).
        resp = self._request(
            "post",
            "/api/chat",
            json=payload,
            timeout=max(float(self.timeout), 180.0),
            role=role or self.role or "vision",
            priority=priority or self.priority,
        )
        self._raise_for_status(resp)
        data = resp.json()
        msg = data.get("message") or {}
        content = str(msg.get("content", "") or "").strip()
        if not content:
            content = str(msg.get("thinking", "") or data.get("response", "")).strip()
        return content

    def embed(self, model: str, text: str, *, role: str | None = None, priority: str | None = None) -> list[float]:
        resp = self._request(
            "post",
            "/api/embeddings",
            json={
                "model": model,
                "prompt": text,
                "keep_alive": "2m",
                "options": merge_inference_options(),
            },
            role=role or self.role or "rag",
            priority=priority or self.priority,
        )
        self._raise_for_status(resp)
        data = resp.json()
        embedding = data.get("embedding")
        if not embedding:
            raise RuntimeError(f"No embedding returned: {json.dumps(data)[:200]}")
        return list(embedding)

    def healthy(self) -> bool:
        try:
            resp = self._request("get", "/api/tags", timeout=5.0)
            return resp.status_code == 200
        except Exception:
            return False


class StickyOllamaClient:
    """One worker's preferred Ollama host (no cross-host failover).

    Scheduling is pull-based: a free worker claims the next queue job and hits
    only its sticky host. On failure the job is requeued so another free worker
    can service it — we never block this worker waiting for remote timeouts.
    """

    def __init__(self, preferred: OllamaClient, fallbacks: Sequence[OllamaClient] | None = None):
        self.preferred = preferred
        self.base_url = preferred.base_url
        # Keep peer URLs for introspection / health only — never call them here.
        others = [c for c in (fallbacks or []) if c.base_url != preferred.base_url]
        others.sort(key=lambda c: (0 if is_loopback_url(c.base_url) else 1, c.base_url))
        self._peers = others
        self._clients = [preferred]
        self.last_url = preferred.base_url

    @property
    def urls(self) -> list[str]:
        return [self.preferred.base_url, *[c.base_url for c in self._peers]]

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        try:
            result = getattr(self.preferred, method)(*args, **kwargs)
            self.last_url = self.preferred.base_url
            return result
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"{self.preferred.base_url}: {exc}") from exc

    def generate(self, *args: Any, **kwargs: Any) -> str:
        return self._call("generate", *args, **kwargs)

    def chat_with_images(self, *args: Any, **kwargs: Any) -> str:
        return self._call("chat_with_images", *args, **kwargs)

    def embed(self, *args: Any, **kwargs: Any) -> list[float]:
        return self._call("embed", *args, **kwargs)

    def healthy(self) -> bool:
        return self.preferred.healthy()


def sticky_timeout_for_url(url: str, timeout: float) -> float:
    """Per-URL HTTP timeout for sticky vision/RAG workers.

    Loopback/GPU hosts used to be hard-capped at 300s so a wedged local call
    failed fast — but local ``qwen3-vl`` on a 1080 regularly exceeds that
    (observed ~7 min/image), which aborted VL mid-flight and left only a small
    text model resident. Allow the full configured vision timeout locally too.
    """
    timeout = max(30.0, float(timeout))
    if is_loopback_url(url):
        return max(120.0, min(timeout, 1800.0))
    return timeout


def make_sticky_ollama_clients(
    urls: Sequence[str],
    timeout: float = 120.0,
    *,
    role: str | None = None,
    priority: str = "batch",
) -> list[StickyOllamaClient]:
    """One sticky client per URL so each free worker pulls the next job."""
    normalized = dedupe_ollama_urls(urls)
    if not normalized:
        normalized = ["http://127.0.0.1:11434"]
    base_clients = [
        OllamaClient(
            url,
            timeout=sticky_timeout_for_url(url, timeout),
            role=role,
            priority=priority,
        )
        for url in normalized
    ]
    return [StickyOllamaClient(preferred, base_clients) for preferred in base_clients]


def make_ollama_client(
    urls: Sequence[str],
    timeout: float = 120.0,
    *,
    refresh: Callable[[], Sequence[str]] | None = None,
) -> OllamaClient | StickyOllamaClient:
    """Compatibility helper: single URL → plain client; multi → first sticky."""
    del refresh  # sticky workers re-read settings at process start / restart
    clients = make_sticky_ollama_clients(urls, timeout=timeout)
    return clients[0]
