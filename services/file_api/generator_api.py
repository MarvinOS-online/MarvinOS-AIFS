"""File API routes for the local image, music, and code generators."""

from __future__ import annotations

import mimetypes
import os
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

import generator_client
from marvinos_common.access import get_current_principal

_FILE_TYPES = {"png", "jpg", "jpeg", "wav", "py", "txt", "js", "sh", "rs", "go", "ts"}


class ImageRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=4000)
    seed: int = 0


class MusicRequest(BaseModel):
    caption: str = Field(..., min_length=1, max_length=4000)
    lyrics: str = ""
    duration: float = 15


class CodeRequest(BaseModel):
    filename: str = "generated.py"
    source: str = Field(..., min_length=1, max_length=200_000)


def _uid() -> int:
    principal = get_current_principal()
    if principal is None:
        raise HTTPException(status_code=401, detail="OS user identity required")
    return int(principal.uid)


def _raise(exc: generator_client.GeneratorError) -> None:
    raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


def register_generator_routes(app: FastAPI) -> None:
    @app.get("/generate/health")
    def generate_health() -> dict[str, Any]:
        _uid()
        return generator_client.health(_uid())

    @app.post("/generate/image")
    def generate_image(req: ImageRequest) -> dict[str, Any]:
        try:
            return generator_client.generate_image(_uid(), req.prompt.strip(), seed=req.seed)
        except generator_client.GeneratorError as exc:
            _raise(exc)
            raise

    @app.post("/generate/music")
    def generate_music(req: MusicRequest) -> dict[str, Any]:
        try:
            return generator_client.generate_music(
                _uid(), req.caption.strip(), lyrics=req.lyrics, duration=req.duration
            )
        except generator_client.GeneratorError as exc:
            _raise(exc)
            raise

    @app.post("/generate/code")
    def generate_code(req: CodeRequest) -> dict[str, Any]:
        try:
            return generator_client.write_code(_uid(), req.filename, req.source)
        except generator_client.GeneratorError as exc:
            _raise(exc)
            raise

    @app.get("/generate/file")
    def generate_file(path: str = Query(..., min_length=1, max_length=4096)) -> Response:
        uid = _uid()
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if ext not in _FILE_TYPES or not path.startswith("/") or "\x00" in path:
            raise HTTPException(status_code=404, detail="Generated file not found")
        try:
            data = generator_client.read_user_file(uid, path)
        except generator_client.GeneratorError as exc:
            raise HTTPException(status_code=404, detail="Generated file not found") from exc
        name = os.path.basename(path)
        kind = "inline" if ext in {"png", "jpg", "jpeg", "wav"} else "attachment"
        return Response(
            data,
            media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
            headers={
                "Content-Disposition": f"{kind}; filename*=UTF-8''{quote(name)}",
                "X-Content-Type-Options": "nosniff",
            },
        )
