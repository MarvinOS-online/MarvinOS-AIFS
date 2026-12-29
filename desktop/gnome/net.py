"""HTTP(S) client for the local MarvinOS native stack (localhost multi-port)."""

from __future__ import annotations

import http.client
import json
import os
import pwd
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Iterator


class ApiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


DEFAULT_FILE_API_SOCK = "/run/marvinos/file-api.sock"
DEFAULT_FILE_API_URL = f"unix://{DEFAULT_FILE_API_SOCK}"
DEFAULT_WHISPER_URL = "http://127.0.0.1:9000"
DEFAULT_SPEECH_URL = "http://127.0.0.1:8000"
_LEGACY_TCP_FILE_API = "http://127.0.0.1:8090"


def _file_api_sock_from_env() -> str:
    return (os.environ.get("MARVINOS_FILE_API_SOCK") or DEFAULT_FILE_API_SOCK).strip()


def _normalize_file_api_origin(raw: str | None) -> str:
    """Prefer the Unix socket when present; migrate legacy TCP defaults."""
    value = (raw or "").strip().rstrip("/") or DEFAULT_FILE_API_URL
    sock = _file_api_sock_from_env()
    if value.startswith("unix://"):
        return value
    if value in {_LEGACY_TCP_FILE_API, "http://localhost:8090"} and os.path.exists(sock):
        return f"unix://{sock}"
    if os.path.exists(sock) and value.startswith("http://127.0.0.1:8090"):
        return f"unix://{sock}"
    return value


def _unix_sock_path(origin: str) -> str | None:
    if origin.startswith("unix://"):
        return origin[len("unix://") :] or None
    return None


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float | None = None):
        super().__init__("localhost", timeout=timeout)
        self._marvinos_sock = sock_path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if self.timeout is not None:
            s.settimeout(self.timeout)
        s.connect(self._marvinos_sock)
        self.sock = s


class _UnixHTTPHandler(urllib.request.HTTPHandler):
    """Must subclass HTTPHandler (not AbstractHTTPHandler) so build_opener
    replaces the default TCP handler; otherwise urllib dials localhost:80.
    """

    def __init__(self, sock_path: str):
        # debuglevel=0 — HTTPHandler.__init__ signature is (debuglevel=0).
        super().__init__()
        self._sock_path = sock_path

    def http_open(self, req: urllib.request.Request):
        def _conn(host: str, timeout: float | None = None):
            return _UnixHTTPConnection(self._sock_path, timeout=timeout)

        return self.do_open(_conn, req)


def _load_local_api_token() -> str:
    """Read the host-local API token (created by marvinos-setup)."""
    env = (os.environ.get("MARVINOS_LOCAL_API_TOKEN") or "").strip()
    if env:
        return env
    candidates = []
    env_file = (os.environ.get("MARVINOS_LOCAL_API_TOKEN_FILE") or "").strip()
    if env_file:
        candidates.append(env_file)
    cfg = (os.environ.get("INDEXER_CONFIG_DIR") or "").strip()
    if cfg:
        candidates.append(os.path.join(cfg, "local-api.token"))
    candidates.extend(
        [
            "/opt/MarvinOS_Data/indexer/config/local-api.token",
            "/etc/marvinos/local-api.token",
        ]
    )
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip()
            if value:
                return value
        except OSError:
            continue
    return ""


def _os_identity_headers() -> dict[str, str]:
    """Identify the logged-in desktop user for FSI/RAG access filtering."""
    uid = os.getuid()
    try:
        username = pwd.getpwuid(uid).pw_name
    except KeyError:
        username = str(uid)
    gids = sorted(set(os.getgroups()))
    headers = {
        "X-MarvinOS-Uid": str(uid),
        "X-MarvinOS-User": username,
        "X-MarvinOS-Gids": ",".join(str(g) for g in gids),
    }
    token = _load_local_api_token()
    if token:
        headers["X-MarvinOS-Token"] = token
    return headers


class Client:
    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        file_api_url: str | None = None,
        whisper_url: str | None = None,
        speech_url: str | None = None,
        api_mode: str | None = None,
    ):
        self.token = token or None
        # Prefer system/peer CA verification for HTTPS. Local stack defaults to http://127.0.0.1.
        self._ssl = ssl.create_default_context()
        self._ssl.minimum_version = ssl.TLSVersion.TLSv1_3
        peer_ca = "/etc/marvinos/peer-ca.pem"
        try:
            if os.path.isfile(peer_ca):
                self._ssl.load_verify_locations(cafile=peer_ca)
        except OSError:
            pass
        # api_mode is accepted for older desktop.json values; always native.
        _ = api_mode
        self.api_mode = "native"
        self.file_api_url = _normalize_file_api_origin(file_api_url or base_url)
        self.whisper_url = (whisper_url or DEFAULT_WHISPER_URL).rstrip("/")
        self.speech_url = (speech_url or DEFAULT_SPEECH_URL).rstrip("/")
        self.base_url = self.file_api_url
        self.gpu_lease = ""
        self.gpu_session_pending = False

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "Client":
        return cls(
            base_url=str(cfg.get("base_url") or "").strip() or None,
            file_api_url=str(cfg.get("file_api_url") or "").strip() or None,
            whisper_url=str(cfg.get("whisper_url") or "").strip() or None,
            speech_url=str(cfg.get("speech_url") or "").strip() or None,
            api_mode="native",
        )

    def _origin_for(self, path: str) -> tuple[str, str]:
        """Return (origin, rewritten_path) for a logical API path."""
        raw = path if path.startswith("/") else f"/{path}"

        if raw.startswith("/file-api/"):
            return self.file_api_url, raw[len("/file-api") :]
        if raw == "/file-api":
            return self.file_api_url, "/"
        if raw.startswith("/whisper/") or raw == "/whisper":
            # Speech now goes through File API so fleet ranking and auth stay in one place.
            return self.file_api_url, raw
        if raw.startswith("/speech/"):
            return self.file_api_url, "/tts" + raw[len("/speech") :]
        if raw == "/speech":
            return self.file_api_url, "/tts"
        # Bare file-api routes (callers may omit prefix).
        return self.file_api_url, raw

    def _url(self, path: str, query: dict[str, Any] | None = None) -> str:
        origin, rewritten = self._origin_for(path)
        sock = _unix_sock_path(origin)
        if sock:
            # urllib Request needs an http URL; the opener connects via the UDS.
            url = "http://localhost" + rewritten
        else:
            url = origin + rewritten
        if query:
            clean = {k: v for k, v in query.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        return url

    def _headers(self, accept: str | None, body: bool) -> dict[str, str]:
        headers = {"Accept": accept or "application/json"}
        if body:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        headers.update(_os_identity_headers())
        if self.gpu_lease:
            headers["X-MarvinOS-Gpu-Lease"] = self.gpu_lease
        return headers

    def _gpu_reserved_error(self, exc: ApiError) -> bool:
        return exc.status == 429 and "GPU reserved" in str(exc)

    def _wait_for_pending_gpu_lease(self, timeout: float = 2.0) -> None:
        """Give a background GPU session request time to finish attaching the lease."""
        if self.gpu_lease or not self.gpu_session_pending:
            return
        deadline = time.time() + max(0.0, float(timeout))
        while time.time() < deadline and not self.gpu_lease and self.gpu_session_pending:
            time.sleep(0.02)

    def open(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        query: dict[str, Any] | None = None,
        timeout: float | None = 30,
        accept: str | None = None,
    ):
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")

        def _send():
            req = urllib.request.Request(
                self._url(path, query),
                data=data,
                headers=self._headers(accept, data is not None),
                method=method,
            )
            return self._urlopen(req, timeout, path)

        try:
            return _send()
        except ApiError as exc:
            if not self._gpu_reserved_error(exc):
                raise
            self._wait_for_pending_gpu_lease()
            if not self.gpu_lease:
                raise
            return _send()

    def _urlopen(self, req: urllib.request.Request, timeout: float | None, path: str = ""):
        origin, _ = self._origin_for(path or "/")
        sock = _unix_sock_path(origin)
        try:
            if sock:
                opener = urllib.request.build_opener(_UnixHTTPHandler(sock))
                return opener.open(req, timeout=timeout)
            return urllib.request.urlopen(req, context=self._ssl, timeout=timeout)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            detail = raw
            try:
                payload = json.loads(raw)
                detail = payload.get("detail") or payload.get("message") or payload
                if isinstance(detail, list):
                    detail = "; ".join(
                        str(item.get("msg") if isinstance(item, dict) else item)
                        for item in detail
                    )
                elif isinstance(detail, dict):
                    detail = detail.get("message") or json.dumps(detail)
            except json.JSONDecodeError:
                pass
            raise ApiError(str(detail or f"HTTP {exc.code}"), exc.code) from exc
        except urllib.error.URLError as exc:
            raise ApiError(f"Cannot reach {origin}: {exc.reason}") from exc
        except OSError as exc:
            raise ApiError(f"Cannot reach {origin}: {exc}") from exc

    def raw(
        self,
        method: str,
        path: str,
        body: bytes,
        content_type: str,
        *,
        query: dict[str, Any] | None = None,
        timeout: float | None = 120,
        accept: str | None = None,
    ) -> tuple[bytes, str]:
        headers = {"Accept": accept or "*/*", "Content-Type": content_type}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        headers.update(_os_identity_headers())
        if self.gpu_lease:
            headers["X-MarvinOS-Gpu-Lease"] = self.gpu_lease
        req = urllib.request.Request(
            self._url(path, query),
            data=body,
            headers=headers,
            method=method,
        )
        with self._urlopen(req, timeout, path) as resp:
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            return resp.read(), ctype

    def transcribe(self, audio: bytes, filename: str = "speech.wav") -> str:
        boundary = "marvinos" + uuid.uuid4().hex
        preamble = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="audio_file"; filename="{filename}"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode()
        body = preamble + audio + f"\r\n--{boundary}--\r\n".encode()
        raw, _ctype = self.raw(
            "POST",
            "/whisper/asr",
            body,
            f"multipart/form-data; boundary={boundary}",
            query={"encode": "true", "task": "transcribe", "output": "txt"},
            timeout=180,
            accept="text/plain",
        )
        return raw.decode("utf-8", "replace").strip()

    def _whisper_audio(self, path: str, audio: bytes, filename: str = "speech.wav", fields: dict | None = None) -> dict:
        boundary = "marvinos" + uuid.uuid4().hex
        parts = []
        for key, value in (fields or {}).items():
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode()
            )
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="audio_file"; filename="{filename}"\r\n'
                "Content-Type: audio/wav\r\n\r\n"
            ).encode()
            + audio
            + b"\r\n"
        )
        body = b"".join(parts) + f"--{boundary}--\r\n".encode()
        raw, _ctype = self.raw(
            "POST",
            path,
            body,
            f"multipart/form-data; boundary={boundary}",
            timeout=60,
            accept="application/json",
        )
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
        return data if isinstance(data, dict) else {}

    def identify_speaker(self, audio: bytes, filename: str = "speech.wav") -> dict:
        return self._whisper_audio("/whisper/speaker/identify", audio, filename)

    def enroll_speaker(self, name: str, audio: bytes, filename: str = "speech.wav") -> dict:
        return self._whisper_audio("/whisper/speaker/enroll", audio, filename, fields={"name": name})

    def list_voices(self) -> dict:
        """Installed TTS voices: {"voices": [{id, label, engine, available}], "default": id}."""
        return self.request("GET", "/speech/v1/voices", timeout=15) or {}

    def synthesize(
        self,
        text: str,
        voice: str | None = None,
        *,
        speed: int | None = None,
        pitch: int | None = None,
        amplitude: int | None = None,
        speaker: int | None = None,
    ) -> bytes:
        # Empty / None voice → speech service default (not a hard-coded "alloy" label).
        payload: dict[str, Any] = {
            "model": "tts-1",
            "input": text,
            "voice": (voice or "").strip() or "",
        }
        if speed is not None:
            payload["speed"] = int(speed)
        if pitch is not None:
            payload["pitch"] = int(pitch)
        if amplitude is not None:
            payload["amplitude"] = int(amplitude)
        if speaker is not None:
            payload["speaker"] = int(speaker)
        body = json.dumps(payload).encode()
        # Prefer mp3; native Piper/espeak shim may return wav — still playable by mpv.
        raw, _ctype = self.raw(
            "POST",
            "/speech/v1/audio/speech",
            body,
            "application/json",
            timeout=120,
            accept="audio/mpeg, audio/wav, audio/*",
        )
        return raw

    def office_health(self) -> dict:
        return self.request("GET", "/file-api/office/health", timeout=30) or {}

    def office_actions(self) -> dict:
        return self.request("GET", "/file-api/office/actions", timeout=30) or {}

    def office_run(
        self,
        action: str,
        params: dict | None = None,
        *,
        wait_seconds: float = 30,
        timeout: float | None = None,
    ) -> dict:
        """Run an office action. Poll ``office_job`` while the returned job is still running."""
        return self.request(
            "POST",
            "/file-api/office/run",
            json_body={"action": action, "params": params or {}, "wait_seconds": wait_seconds},
            timeout=timeout if timeout is not None else float(wait_seconds) + 45,
        ) or {}

    def office_job(self, job_id: str) -> dict:
        jid = urllib.parse.quote(job_id, safe="")
        return self.request("GET", f"/file-api/office/jobs/{jid}", timeout=30) or {}

    def office_cancel(self, job_id: str) -> dict:
        jid = urllib.parse.quote(job_id, safe="")
        return self.request("POST", f"/file-api/office/jobs/{jid}/cancel", json_body={}, timeout=30) or {}

    def chat_health(self) -> dict:
        return self.request("GET", "/file-api/chat/health", timeout=10) or {}

    def chat_session_create(
        self,
        *,
        restrict_path: str | None = None,
        assistant_name: str | None = None,
        mode: str = "auto",
        scope: str = "local",
        chat_model: str | None = None,
    ) -> dict:
        return self.request(
            "POST",
            "/file-api/chat/sessions",
            json_body={
                "chat_model": chat_model,
                "restrict_path": restrict_path,
                "assistant_name": assistant_name,
                "mode": mode,
                "scope": scope,
            },
            timeout=15,
        ) or {}

    def chat_session_list(self) -> dict:
        return self.request("GET", "/file-api/chat/sessions", timeout=15) or {}

    def chat_session_get(self, session_id: str) -> dict:
        return self.request(
            "GET",
            f"/file-api/chat/sessions/{session_id}",
            timeout=15,
        ) or {}

    def chat_session_utterance(self, session_id: str, content: str) -> dict:
        return self.request(
            "POST",
            f"/file-api/chat/sessions/{session_id}/utterance",
            json_body={"content": content},
            timeout=15,
        ) or {}

    def chat_session_clear(self, session_id: str) -> dict:
        return self.request(
            "POST",
            f"/file-api/chat/sessions/{session_id}/clear",
            json_body={},
            timeout=10,
        ) or {}

    def chat_session_delete(self, session_id: str) -> dict:
        return self.request(
            "DELETE",
            f"/file-api/chat/sessions/{session_id}",
            timeout=10,
        ) or {}

    def chat_tools(self, session_id: str = "") -> dict:
        return self.request(
            "GET", "/file-api/chat/tools", query={"session_id": session_id or None}, timeout=20
        ) or {}

    def chat_set_deep_thinking(self, session_id: str, enabled: bool, model: str | None = None) -> dict:
        body: dict[str, Any] = {"deep_thinking": bool(enabled)}
        if model is not None:
            body["model"] = model
        return self.request(
            "POST", f"/file-api/chat/sessions/{session_id}/tools", json_body=body, timeout=120
        ) or {}

    def chat_deep_catalog(self, refresh: bool = False) -> dict:
        return self.request(
            "GET", "/file-api/chat/deep-thinking/catalog", query={"refresh": "true" if refresh else None}, timeout=300
        ) or {}

    def chat_deep_install(self, models: list[str]) -> dict:
        return self.request(
            "POST", "/file-api/ops/deep-thinking/models", json_body={"models": list(models)}, timeout=180
        ) or {}

    def chat_deep_engine_install(self) -> dict:
        return self.request("POST", "/file-api/ops/deep-thinking/engine", json_body={}, timeout=960) or {}

    def chat_deep_install_status(self) -> dict:
        return self.request("GET", "/file-api/chat/deep-thinking/install", timeout=20) or {}

    def chat_set_model(self, session_id: str, model: str) -> dict:
        return self.request(
            "POST", f"/file-api/chat/sessions/{session_id}/model", json_body={"model": model}, timeout=60
        ) or {}

    def chat_deep_thinking(
        self, session_id: str, prompt: str, *, model: str = "", reasoning_effort: str = "high",
        timeout: float = 3600,
    ) -> dict:
        body: dict[str, Any] = {"prompt": prompt, "reasoning_effort": reasoning_effort}
        if model:
            body["model"] = model
        return self.request(
            "POST", f"/file-api/chat/sessions/{session_id}/deep-thinking", json_body=body, timeout=timeout
        ) or {}

    def chat_launch(
        self,
        *,
        ask_path: str | None = None,
        diagnose_unit: str | None = None,
        train_voice: bool = False,
        question: str | None = None,
    ) -> dict:
        return self.request(
            "POST",
            "/file-api/chat/launch",
            json_body={
                "ask_path": ask_path,
                "diagnose_unit": diagnose_unit,
                "train_voice": train_voice,
                "question": question,
            },
            timeout=15,
        ) or {}

    def chat_search(
        self,
        query: str,
        *,
        mode: str = "both",
        scope: str = "local",
        limit: int = 25,
        rank: bool = True,
        restrict_path: str | None = None,
        session_id: str | None = None,
        show_all: bool = False,
        narrow: bool = True,
        timeout: float = 90,
    ) -> dict:
        return self.request(
            "POST",
            "/file-api/chat/search",
            json_body={
                "query": query,
                "mode": mode,
                "scope": scope,
                "limit": limit,
                "rank": rank,
                "build_context": True,
                "restrict_path": restrict_path,
                "session_id": session_id,
                "show_all": show_all,
                "narrow": narrow,
            },
            timeout=timeout,
        ) or {}

    def web_health(self) -> dict:
        return self.request("GET", "/file-api/web/health", timeout=10) or {}

    def web_research(self, query: str, *, max_pages: int = 3, timeout: float = 900) -> dict:
        return self.request(
            "POST",
            "/file-api/web/research",
            json_body={"query": query, "max_pages": max_pages},
            timeout=timeout,
        ) or {}

    def sanitize_health(self) -> dict:
        return self.request("GET", "/file-api/sanitize/health", timeout=10) or {}

    def sanitize(self, text: str = "", *, blob: str | None = None, timeout: float = 900) -> dict:
        body: dict[str, str] = {}
        if text or blob is None:
            body["text"] = text
        if blob is not None:
            body["blob"] = blob
        return self.request(
            "POST",
            "/file-api/sanitize",
            json_body=body,
            timeout=timeout,
        ) or {}

    def vision_clusters(
        self,
        kind: str,
        *,
        named: str = "unknown",
        limit: int = 80,
        offset: int = 0,
    ) -> dict:
        return self.request(
            "GET",
            "/file-api/vision/clusters",
            query={"kind": kind, "named": named, "limit": limit, "offset": offset},
            timeout=30,
        ) or {}

    def vision_cluster(self, entity_id: str) -> dict:
        from urllib.parse import quote

        return self.request(
            "GET",
            f"/file-api/vision/clusters/{quote(entity_id, safe='')}",
            timeout=30,
        ) or {}

    def vision_overlaps(
        self,
        *,
        named: str = "all",
        limit: int = 80,
        offset: int = 0,
    ) -> dict:
        return self.request(
            "GET",
            "/file-api/vision/overlaps",
            query={"named": named, "limit": limit, "offset": offset},
            timeout=30,
        ) or {}

    def vision_crop(self, detection_id: int, *, timeout: float = 20) -> bytes:
        data, _ctype = self.bytes(
            f"/file-api/vision/crops/{int(detection_id)}",
            timeout=timeout,
        )
        return data

    def vision_name(self, entity_id: str, name: str) -> dict:
        from urllib.parse import quote

        return self.request(
            "POST",
            f"/file-api/vision/clusters/{quote(entity_id, safe='')}/name",
            json_body={"name": name},
            timeout=60,
        ) or {}

    def vision_clear_name(self, entity_id: str) -> dict:
        from urllib.parse import quote

        return self.request(
            "DELETE",
            f"/file-api/vision/clusters/{quote(entity_id, safe='')}/name",
            timeout=60,
        ) or {}

    def vision_folder(
        self,
        *,
        entity_id: str = "",
        entity_ids: list[str] | None = None,
        open_folder: bool = True,
    ) -> dict:
        body: dict[str, Any] = {"open": open_folder}
        if entity_id:
            body["entity_id"] = entity_id
        if entity_ids:
            body["entity_ids"] = entity_ids
        return self.request(
            "POST",
            "/file-api/vision/folder",
            json_body=body,
            timeout=60,
        ) or {}

    def vision_merge(self, entity_ids: list[str]) -> dict:
        return self.request(
            "POST",
            "/file-api/vision/merge",
            json_body={"entity_ids": entity_ids},
            timeout=180,
        ) or {}

    def vision_split(self, entity_id: str, detection_ids: list[int]) -> dict:
        from urllib.parse import quote

        return self.request(
            "POST",
            f"/file-api/vision/clusters/{quote(entity_id, safe='')}/split",
            json_body={"detection_ids": detection_ids},
            timeout=120,
        ) or {}

    def vision_trash(self, entity_id: str) -> dict:
        from urllib.parse import quote

        return self.request(
            "POST",
            f"/file-api/vision/clusters/{quote(entity_id, safe='')}/trash",
            json_body={},
            timeout=180,
        ) or {}

    def gpu_session(
        self,
        action: str = "status",
        *,
        owner: str = "",
        reason: str = "",
        lease_id: str = "",
        ttl_sec: float | None = None,
        timeout: float = 20,
    ) -> dict:
        if (action or "status").strip().lower() == "status" and not owner and not lease_id:
            return self.request("GET", "/file-api/gpu/session", timeout=timeout) or {}
        body: dict[str, Any] = {"action": action, "owner": owner, "reason": reason, "lease_id": lease_id}
        if ttl_sec is not None:
            body["ttl_sec"] = ttl_sec
        return self.request(
            "POST", "/file-api/gpu/session", json_body=body, timeout=timeout
        ) or {}

    def llm_health(self, role: str = "text") -> dict:
        return self.request("GET", "/file-api/llm/health", query={"role": role}, timeout=20) or {}

    def llm_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        role: str = "text",
        model: str = "",
        options: dict[str, Any] | None = None,
        keep_alive: str = "15m",
        timeout: float = 240,
    ) -> dict:
        return self.request(
            "POST",
            "/file-api/llm/chat",
            json_body={
                "role": role,
                "priority": "interactive",
                "model": model,
                "messages": messages,
                "stream": False,
                "keep_alive": keep_alive,
                "options": options or {},
            },
            timeout=timeout,
        ) or {}

    def llm_generate(
        self,
        prompt: str,
        *,
        role: str = "text",
        model: str = "",
        system: str | None = None,
        options: dict[str, Any] | None = None,
        timeout: float = 240,
    ) -> dict:
        body: dict[str, Any] = {
            "role": role,
            "priority": "interactive",
            "model": model,
            "prompt": prompt,
            "options": options or {},
        }
        if system:
            body["system"] = system
        return self.request(
            "POST", "/file-api/llm/generate", json_body=body, timeout=timeout
        ) or {}

    def llm_embed(self, text: str, *, role: str = "rag", model: str = "", timeout: float = 120) -> dict:
        return self.request(
            "POST",
            "/file-api/llm/embed",
            json_body={"role": role, "priority": "interactive", "model": model, "input": text},
            timeout=timeout,
        ) or {}

    def llm_look(
        self,
        *,
        file_id: int | None = None,
        path: str | None = None,
        question: str = "What is this file, and what is in it?",
        timeout: float = 240,
    ) -> dict:
        body: dict[str, Any] = {"question": question}
        if file_id is not None:
            body["file_id"] = int(file_id)
        if path:
            body["path"] = path
        return self.request(
            "POST", "/file-api/llm/look", json_body=body, timeout=timeout
        ) or {}

    def llm_vision(
        self,
        images: list[str],
        *,
        question: str = "What is this file, and what is in it?",
        timeout: float = 240,
    ) -> dict:
        return self.request(
            "POST",
            "/file-api/llm/vision",
            json_body={"question": question, "images": images, "priority": "interactive"},
            timeout=timeout,
        ) or {}

    def request(
        self,
        method: str,
        path: str,
        json_body: Any = None,
        *,
        query: dict[str, Any] | None = None,
        timeout: float | None = 30,
    ) -> Any:
        with self.open(
            method, path, json_body=json_body, query=query, timeout=timeout
        ) as resp:
            raw = resp.read()
        if not raw:
            return None
        return json.loads(raw.decode("utf-8"))

    def bytes(
        self,
        path: str,
        *,
        timeout: float | None = 30,
    ) -> tuple[bytes, str]:
        with self.open("GET", path, timeout=timeout, accept="*/*") as resp:
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            return resp.read(), ctype

    def iter_lines(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        timeout: float | None = None,
        accept: str | None = None,
    ) -> Iterator[str]:
        resp = self.open(
            method,
            path,
            json_body=json_body,
            timeout=timeout,
            accept=accept,
        )
        try:
            while True:
                line = resp.readline()
                if not line:
                    break
                yield line.decode("utf-8", "replace")
        finally:
            resp.close()
