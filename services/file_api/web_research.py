"""Host-local MarvinOS web research client.

File API and Chat call the loopback web-search service. Apps must not open
SearXNG, Crawl4AI, or port 8093 themselves.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import HTTPException

from marvinos_common.local_auth import load_local_api_token

WEB_HEALTH_TIMEOUT = 8.0
WEB_RESEARCH_TIMEOUT = 900.0


def web_search_url() -> str:
    return (os.environ.get("MARVINOS_WEB_SEARCH_URL") or "http://127.0.0.1:8093").rstrip("/")


def _token_headers() -> dict[str, str]:
    token = (load_local_api_token() or "").strip()
    if not token:
        return {}
    return {"x-marvinos-token": token}


def web_health() -> dict[str, Any]:
    try:
        with httpx.Client(timeout=WEB_HEALTH_TIMEOUT) as client:
            resp = client.get(f"{web_search_url()}/web/health")
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"Web search is not ready: {exc}") from exc
    if resp.status_code >= 400:
        raise HTTPException(status_code=503, detail="Web search is not ready")
    try:
        data = resp.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Web search health returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="Web search health returned invalid JSON")
    return data


def web_research(query: str, max_pages: int = 3) -> dict[str, Any]:
    text = (query or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="query is required")
    pages = max(1, min(int(max_pages or 3), 8))
    try:
        with httpx.Client(timeout=WEB_RESEARCH_TIMEOUT) as client:
            resp = client.post(
                f"{web_search_url()}/web/research",
                headers={"Content-Type": "application/json", **_token_headers()},
                json={"query": text, "max_pages": pages},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail=f"Web search failed: {exc}") from exc
    if resp.status_code >= 400:
        detail = "Web search failed"
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("detail"):
                detail = str(body["detail"])
        except ValueError:
            detail = (resp.text or detail)[:240]
        status = resp.status_code if resp.status_code in {400, 401, 422, 502, 503} else 502
        raise HTTPException(status_code=status, detail=detail)
    try:
        data = resp.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Web search returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=502, detail="Web search returned invalid JSON")
    return data


def web_page_text(page: dict[str, Any] | None, snippet: str = "") -> str:
    """Prefer on-screen vision text; fall back to markdown if vision failed."""
    row = page if isinstance(page, dict) else {}
    visible = str(row.get("visible_text") or "").strip()
    if visible:
        return visible
    return str(row.get("markdown") or snippet or "").strip()

