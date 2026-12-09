"""HTTP(S) client for the local MarvinOS native stack (localhost multi-port)."""

from __future__ import annotations

import http.client
import json
import os
import pwd
import socket
import ssl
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
        if raw.startswith("/whisper/"):
            return self.whisper_url, raw[len("/whisper") :]
        if raw == "/whisper":
            return self.whisper_url, "/"
        if raw.startswith("/speech/"):
            return self.speech_url, raw[len("/speech") :]
        if raw == "/speech":
            return self.speech_url, "/"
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
        return headers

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
        req = urllib.request.Request(
            self._url(path, query),
            data=data,
            headers=self._headers(accept, data is not None),
            method=method,
        )
        return self._urlopen(req, timeout, path)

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

    def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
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
