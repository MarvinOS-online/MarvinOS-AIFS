"""Host-local MarvinOS sanitizer client.

File API proxies the loopback sanitizer service. Apps must not open Ollama
or port 8094 themselves.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import HTTPException

from marvinos_common.local_auth import load_local_api_token

SANITIZE_HEALTH_TIMEOUT = 8.0
SANITIZE_TIMEOUT = 900.0
_PASSTHROUGH_STATUS = {400, 401, 422, 500, 502, 503}


def sanitizer_url() -> str:
    return (os.environ.get("MARVINOS_SANITIZER_URL") or "http://127.0.0.1:8094").rstrip("/")


def _token_headers() -> dict[str, str]:
    token = (load_local_api_token() or "").strip()
    if not token:
        return {}
    return {"x-marvinos-token": token}


def sanitize_health() -> dict[str, Any]:
    try:
        with httpx.Client(timeout=SANITIZE_HEALTH_TIMEOUT) as client:
            resp = client.get(f"{sanitizer_url()}/sanitize/health")
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"Sanitizer is not ready: {exc}") from exc
    if resp.status_code >= 400:
        raise HTTPException(status_code=503, detail="Sanitizer is not ready")
    try:
        data = resp.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Sanitizer health returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="Sanitizer health returned invalid JSON")
    return data


def sanitize_text(*, text: str | None = None, blob: str | None = None) -> dict[str, Any]:
    if text is None and blob is None:
        raise HTTPException(status_code=400, detail="text or blob is required")
    payload: dict[str, str] = {}
    if text is not None:
        payload["text"] = text
    if blob is not None:
        payload["blob"] = blob
    try:
        with httpx.Client(timeout=SANITIZE_TIMEOUT) as client:
            resp = client.post(
                f"{sanitizer_url()}/sanitize",
                headers={"Content-Type": "application/json", **_token_headers()},
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"Sanitizer failed: {exc}") from exc
    if resp.status_code >= 400:
        detail = "Sanitizer failed"
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("detail"):
                detail = str(body["detail"])
        except ValueError:
            detail = (resp.text or detail)[:240]
        status = resp.status_code if resp.status_code in _PASSTHROUGH_STATUS else 502
        raise HTTPException(status_code=status, detail=detail)
    try:
        data = resp.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Sanitizer returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="Sanitizer returned invalid JSON")
    return data
