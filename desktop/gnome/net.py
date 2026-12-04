"""HTTP(S) client for the local MarvinOS native stack (localhost multi-port)."""

from __future__ import annotations

import json
import os
import pwd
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


DEFAULT_FILE_API_URL = "http://127.0.0.1:8090"
DEFAULT_WHISPER_URL = "http://127.0.0.1:9000"
DEFAULT_SPEECH_URL = "http://127.0.0.1:8000"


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
        self.file_api_url = (file_api_url or base_url or DEFAULT_FILE_API_URL).rstrip("/")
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
        try:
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
            origin, _ = self._origin_for(path or "/")
            raise ApiError(f"Cannot reach {origin}: {exc.reason}") from exc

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

    def synthesize(self, text: str, voice: str | None = None) -> bytes:
        body = json.dumps(
            {"model": "tts-1", "input": text, "voice": (voice or "alloy")}
        ).encode()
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
