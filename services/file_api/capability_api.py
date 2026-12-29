"""Engine-neutral File API routes for models, vision look, and speech."""

from __future__ import annotations

import base64
import io
import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from marvinos_common import gpu_session
from marvinos_common.fleet_router import mark_failed, mark_healthy, rank_endpoints
from marvinos_common.token_engine import (
    EngineError,
    engine_health,
    scheduled_chat,
    scheduled_embed,
    scheduled_generate,
    scheduled_vision,
)
from sanitizer import sanitize_health, sanitize_text
from web_research import web_health, web_research

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
LOOK_MAX_WIDTH = 1920
LOOK_MAX_HEIGHT = 1080
DEFAULT_LOOK_QUESTION = "What is this file, and what is in it?"
_HOP_BY_HOP = {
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


class LlmChatRequest(BaseModel):
    role: str = "text"
    priority: str = "interactive"
    model: str = ""
    messages: list[dict[str, Any]] = Field(default_factory=list)
    stream: bool = False
    keep_alive: str = "15m"
    options: dict[str, Any] | None = None


class LlmGenerateRequest(BaseModel):
    role: str = "text"
    priority: str = "interactive"
    model: str = ""
    prompt: str = ""
    system: str | None = None
    options: dict[str, Any] | None = None


class LlmEmbedRequest(BaseModel):
    role: str = "rag"
    priority: str = "interactive"
    model: str = ""
    input: str = ""


class LlmVisionRequest(BaseModel):
    question: str = DEFAULT_LOOK_QUESTION
    images: list[str] = Field(default_factory=list)
    model: str = ""
    priority: str = "interactive"
    options: dict[str, Any] | None = None


class WebResearchRequest(BaseModel):
    query: str = ""
    max_pages: int = Field(3, ge=1, le=8)


class SanitizeRequest(BaseModel):
    text: str | None = None
    blob: str | None = None


class LlmLookRequest(BaseModel):
    file_id: int | None = None
    path: str | None = None
    question: str = DEFAULT_LOOK_QUESTION
    model: str = ""
    priority: str = "interactive"


def _engine_http(exc: EngineError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


def _whisper_url() -> str:
    return (os.environ.get("MARVINOS_WHISPER_URL") or "http://127.0.0.1:9000").rstrip("/")


def _tts_url() -> str:
    return (os.environ.get("MARVINOS_TTS_URL") or "http://127.0.0.1:8000").rstrip("/")


def _image_to_b64(path: Path) -> str:
    try:
        from PIL import Image
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"image support unavailable: {exc}") from exc
    with Image.open(path) as image:
        frame = image.convert("RGB")
        frame.thumbnail((LOOK_MAX_WIDTH, LOOK_MAX_HEIGHT))
        buf = io.BytesIO()
        frame.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _pdf_first_page_b64(path: Path) -> str | None:
    if not shutil_which("pdftoppm"):
        return None
    with tempfile.TemporaryDirectory(prefix="marvinos-look-") as tmp:
        out = Path(tmp) / "page"
        try:
            subprocess.run(
                ["pdftoppm", "-jpeg", "-f", "1", "-l", "1", "-singlefile", str(path), str(out)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        except Exception:
            return None
        jpeg = Path(str(out) + ".jpg")
        if not jpeg.is_file():
            return None
        return _image_to_b64(jpeg)


def shutil_which(name: str) -> str | None:
    from shutil import which

    return which(name)


def _raw_b64(value: str) -> str:
    text = str(value or "").strip()
    if text.lower().startswith("data:") and "," in text:
        return text.split(",", 1)[1].strip()
    return text


def _require_role(role: str, allowed: set[str]) -> str:
    clean = (role or "").strip().lower()
    if clean not in allowed:
        raise HTTPException(status_code=400, detail="unknown role")
    return clean


def register_capability_routes(
    app: FastAPI,
    *,
    repo: Any,
    interactive_hold: Callable[[], Any],
    require_path_access: Callable[[str], None],
    to_host_path: Callable[[str], str],
) -> None:
    def _run_interactive(priority: str, fn):
        if gpu_session.blocks_current_request():
            raise HTTPException(
                status_code=429,
                detail="GPU reserved for an active voice session",
                headers={"Retry-After": "5"},
            )
        if (priority or "interactive").strip().lower() == "interactive":
            with interactive_hold():
                return fn()
        return fn()

    @app.get("/llm/health")
    def llm_health(role: str = Query("text")) -> dict[str, Any]:
        try:
            return engine_health(role)
        except EngineError as exc:
            raise _engine_http(exc) from exc

    @app.post("/llm/chat")
    def llm_chat(req: LlmChatRequest) -> dict[str, Any]:
        if req.stream:
            raise HTTPException(status_code=400, detail="stream: true is not available yet")
        if not req.messages:
            raise HTTPException(status_code=400, detail="messages are required")
        role = _require_role(req.role or "text", {"text", "rag", "vision"})
        images: list[str] = []
        if role == "vision":
            for message in req.messages:
                raw = message.get("images") if isinstance(message, dict) else None
                if isinstance(raw, list):
                    images.extend(_raw_b64(item) for item in raw if str(item).strip())
            images = [item for item in images if item]
        try:
            if role == "vision" and images:
                prompt = ""
                for message in req.messages:
                    if isinstance(message, dict) and message.get("role") == "user":
                        prompt = str(message.get("content") or "")
                return _run_interactive(
                    req.priority,
                    lambda: scheduled_vision(
                        prompt or DEFAULT_LOOK_QUESTION,
                        images,
                        model=req.model,
                        options=req.options,
                        priority=req.priority,
                    ),
                )
            # Text chat goes through the Ollama client, which sends think: false
            # and copies a thinking field into message.content when needed.
            return _run_interactive(
                req.priority,
                lambda: scheduled_chat(
                    req.messages,
                    role=role,
                    model=req.model,
                    options=req.options,
                    keep_alive=req.keep_alive,
                    priority=req.priority,
                ),
            )
        except EngineError as exc:
            raise _engine_http(exc) from exc

    @app.post("/llm/generate")
    def llm_generate(req: LlmGenerateRequest) -> dict[str, Any]:
        if not (req.prompt or "").strip():
            raise HTTPException(status_code=400, detail="prompt is required")
        role = _require_role(req.role or "text", {"text", "rag", "vision"})
        try:
            # Text generate uses the same think: false path as chat.
            return _run_interactive(
                req.priority,
                lambda: scheduled_generate(
                    req.prompt,
                    role=role,
                    model=req.model,
                    system=req.system,
                    options=req.options,
                    priority=req.priority,
                ),
            )
        except EngineError as exc:
            raise _engine_http(exc) from exc

    @app.post("/llm/embed")
    def llm_embed(req: LlmEmbedRequest) -> dict[str, Any]:
        if not (req.input or "").strip():
            raise HTTPException(status_code=400, detail="input is required")
        role = _require_role(req.role or "rag", {"text", "rag", "vision"})
        try:
            return _run_interactive(
                req.priority,
                lambda: scheduled_embed(
                    req.input,
                    role=role,
                    model=req.model,
                    priority=req.priority,
                ),
            )
        except EngineError as exc:
            raise _engine_http(exc) from exc

    @app.post("/llm/vision")
    def llm_vision(req: LlmVisionRequest) -> dict[str, Any]:
        images = [_raw_b64(item) for item in req.images if str(item).strip()]
        images = [item for item in images if item]
        if not images:
            raise HTTPException(status_code=400, detail="images are required")
        try:
            return _run_interactive(
                req.priority,
                lambda: scheduled_vision(
                    req.question or DEFAULT_LOOK_QUESTION,
                    images,
                    model=req.model,
                    options=req.options,
                    priority=req.priority,
                ),
            )
        except EngineError as exc:
            raise _engine_http(exc) from exc

    @app.post("/llm/look")
    def llm_look(req: LlmLookRequest) -> dict[str, Any]:
        rec = None
        if req.file_id is None and not (req.path or "").strip():
            raise HTTPException(status_code=400, detail="file_id or path is required")
        if req.file_id is not None:
            rec = repo.get_by_id(int(req.file_id))
        elif (req.path or "").strip():
            rec = repo.get_by_path(str(req.path).strip())
        if rec is None or getattr(rec, "deleted", False):
            raise HTTPException(status_code=404, detail="File not found")
        require_path_access(rec.path)
        host = Path(to_host_path(rec.path))
        if not host.is_file():
            raise HTTPException(status_code=404, detail="File missing on disk")
        question = (req.question or "").strip() or DEFAULT_LOOK_QUESTION
        suffix = host.suffix.lower()
        images: list[str] = []
        kind = "file"
        if suffix in IMAGE_SUFFIXES:
            images = [_image_to_b64(host)]
            kind = "image"
        elif suffix == ".pdf":
            page = _pdf_first_page_b64(host)
            if page:
                images = [page]
                kind = "pdf"
        extracted = str(getattr(rec, "extracted_text", "") or "").strip()
        description = str(getattr(rec, "image_description", "") or "").strip()
        try:
            if images:
                prompt = question
                if extracted:
                    prompt += "\n\nExtracted text:\n" + extracted[:4000]
                if description:
                    prompt += "\n\nIndexed description:\n" + description[:1000]
                result = _run_interactive(
                    req.priority,
                    lambda: scheduled_vision(
                        prompt,
                        images,
                        model=req.model,
                        priority=req.priority,
                    ),
                )
            elif extracted or description:
                kind = "text"
                context = extracted[:8000] or description
                result = _run_interactive(
                    req.priority,
                    lambda: scheduled_chat(
                        [
                            {
                                "role": "system",
                                "content": (
                                    "Describe the file from the provided contents. "
                                    "Say what it is and what is in it. Do not invent details."
                                ),
                            },
                            {
                                "role": "user",
                                "content": f"{question}\n\nFile: {host.name}\n\n{context}",
                            },
                        ],
                        role="text",
                        priority=req.priority,
                    ),
                )
            else:
                raise HTTPException(
                    status_code=415,
                    detail="This file type cannot be looked at yet",
                )
        except EngineError as exc:
            raise _engine_http(exc) from exc
        result["file_id"] = rec.id
        result["path"] = rec.path
        result["kind"] = kind
        return result

    async def _proxy_speech(service: str, local_url: str, subpath: str, request: Request, timeout: float):
        body = await request.body()
        targets = rank_endpoints(service, local_url=local_url)
        if not targets:
            raise HTTPException(status_code=503, detail=f"No ranked {service} endpoint is ready")
        last_exc: Exception | None = None
        headers_in = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _HOP_BY_HOP
            and not k.lower().startswith("x-marvinos-")
            and k.lower() not in {"authorization", "cookie"}
        }
        for ep in targets:
            url = f"{ep.url.rstrip('/')}/{subpath.lstrip('/')}"
            if request.url.query:
                url = f"{url}?{request.url.query}"
            headers = {**headers_in, **ep.headers}
            client = httpx.AsyncClient(timeout=timeout, verify=ep.verify_tls)
            req = client.build_request(request.method, url, headers=headers, content=body)
            try:
                upstream = await client.send(req, stream=True)
            except httpx.HTTPError as exc:
                await client.aclose()
                mark_failed(ep.url)
                last_exc = exc
                continue
            if upstream.status_code >= 502:
                await upstream.aclose()
                await client.aclose()
                mark_failed(ep.url)
                last_exc = RuntimeError(f"{ep.name}: HTTP {upstream.status_code}")
                continue
            mark_healthy(ep.url)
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
        raise HTTPException(
            status_code=502,
            detail=f"All {service} providers unavailable: {last_exc}",
        )

    @app.get("/web/health")
    def web_health_facade() -> dict[str, Any]:
        return web_health()

    @app.post("/web/research")
    def web_research_facade(req: WebResearchRequest) -> dict[str, Any]:
        return web_research(req.query, req.max_pages)

    @app.get("/sanitize/health")
    def sanitize_health_facade() -> dict[str, Any]:
        return sanitize_health()

    @app.post("/sanitize")
    def sanitize_facade(req: SanitizeRequest) -> dict[str, Any]:
        if gpu_session.blocks_current_request():
            raise HTTPException(
                status_code=429,
                detail="GPU reserved for an active voice session",
                headers={"Retry-After": "5"},
            )
        return sanitize_text(text=req.text, blob=req.blob)

    @app.api_route("/whisper/{subpath:path}", methods=["GET", "POST"])
    async def whisper_facade(subpath: str, request: Request) -> Response:
        return await _proxy_speech("whisper", _whisper_url(), subpath, request, 300.0)

    @app.api_route("/tts/{subpath:path}", methods=["GET", "POST"])
    async def tts_facade(subpath: str, request: Request) -> Response:
        return await _proxy_speech("tts", _tts_url(), subpath, request, 120.0)
