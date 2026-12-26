"""Host model catalog and role assignment for Ollama models."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from marvinos_common.model_roles import (
    current_role_models,
    normalize_model_name,
    public_roles,
    rebuild_warning,
    role_spec,
    write_role_model,
)
from marvinos_common.ollama_client import is_loopback_url


class ModelApplyRequest(BaseModel):
    role: str = Field(..., min_length=1, max_length=32)
    model: str = Field(..., min_length=1, max_length=120)
    confirm_rebuild: bool = False
    fleet: bool = True


class ModelPullRequest(BaseModel):
    model: str = Field(..., min_length=1, max_length=120)
    fleet: bool = True


def _settings():
    from marvinos_common.config import get_settings

    return get_settings()


_REPO = None


def _repo():
    if _REPO is None:
        raise HTTPException(status_code=503, detail="Model routes are not ready")
    return _REPO


def _tag_models(url: str, *, timeout: float = 4.0) -> list[dict[str, Any]]:
    base = url.rstrip("/")
    try:
        with httpx.Client(timeout=timeout, verify=is_loopback_url(base)) as client:
            resp = client.get(f"{base}/api/tags")
        if resp.status_code != 200:
            return []
        rows = []
        for item in (resp.json() or {}).get("models") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("model") or "").strip()
            if not name:
                continue
            details = item.get("details") if isinstance(item.get("details"), dict) else {}
            rows.append(
                {
                    "name": name,
                    "size": item.get("size"),
                    "family": details.get("family") or "",
                    "parameter_size": details.get("parameter_size") or "",
                }
            )
        return rows
    except Exception:
        return []


def _catalog() -> list[dict[str, Any]]:
    settings = _settings()
    urls: list[tuple[str, str]] = []
    seen: set[str] = set()
    for role in ("text", "rag", "vision"):
        for url in settings.resolved_ollama_urls(role=role, rank=False):
            key = url.rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)
            urls.append((url, role))
    by_name: dict[str, dict[str, Any]] = {}
    for url, _role in urls:
        host = "local" if is_loopback_url(url) else url
        for row in _tag_models(url):
            current = by_name.setdefault(
                row["name"],
                {
                    "name": row["name"],
                    "size": row.get("size"),
                    "family": row.get("family") or "",
                    "parameter_size": row.get("parameter_size") or "",
                    "hosts": [],
                },
            )
            if host not in current["hosts"]:
                current["hosts"].append(host)
            if not current.get("size") and row.get("size"):
                current["size"] = row.get("size")
    return sorted(by_name.values(), key=lambda row: str(row["name"]).lower())


def _model_present(model: str) -> bool:
    wanted = model.strip()
    for row in _catalog():
        name = str(row.get("name") or "")
        if name == wanted or name.split(":")[0] == wanted:
            return True
    return False


def _pull_local(model: str) -> None:
    settings = _settings()
    url = (settings.ollama_base_url or "http://127.0.0.1:11434").rstrip("/")
    if not is_loopback_url(url):
        # Thin clients pull through the fleet Ollama facade when local Ollama is absent.
        urls = settings.resolved_ollama_urls(role="text", rank=False)
        url = (urls[0] if urls else url).rstrip("/")
    try:
        with httpx.Client(timeout=900.0, verify=is_loopback_url(url)) as client:
            resp = client.post(f"{url}/api/pull", json={"name": model, "stream": False})
        if resp.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"Ollama pull failed: {resp.text[:240]}")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Ollama pull failed: {exc}") from exc


def _qdrant_headers() -> dict[str, str]:
    settings = _settings()
    key = str(settings.qdrant_api_key or "").strip()
    return {"api-key": key} if key else {}


def _delete_rag_collection() -> None:
    settings = _settings()
    uri = str(settings.qdrant_uri or "").rstrip("/")
    collection = str(settings.qdrant_collection or "marvinos_files")
    if not uri:
        return
    verify: Any = True
    if uri.startswith("https://"):
        try:
            from marvinos_common import fleet_roster

            verify = fleet_roster.peer_ssl_verify(uri)
        except Exception:
            verify = False
    elif uri.startswith("http://127.") or uri.startswith("http://localhost"):
        verify = True
    try:
        with httpx.Client(timeout=60.0, verify=verify) as client:
            resp = client.delete(f"{uri}/collections/{collection}", headers=_qdrant_headers())
        if resp.status_code not in {200, 404}:
            raise HTTPException(
                status_code=502,
                detail=f"Could not clear the RAG collection: HTTP {resp.status_code}",
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not clear the RAG collection: {exc}") from exc
    pending = Path(settings.data_dir) / "rag_pending_upserts"
    if pending.is_dir():
        shutil.rmtree(pending, ignore_errors=True)
        pending.mkdir(parents=True, exist_ok=True)


def _requeue_rag() -> int:
    repo = _repo()
    with repo.connect() as conn:
        cur = conn.execute(
            """
            UPDATE files
            SET rag_status = 'pending'
            WHERE deleted = 0
              AND content_type IN ('text', 'document')
              AND extracted_text IS NOT NULL
            """
        )
        return int(cur.rowcount or 0)


def _requeue_vision() -> int:
    repo = _repo()
    with repo.connect() as conn:
        cur = conn.execute(
            """
            UPDATE files
            SET processing_status = 'pending_vision',
                image_description = NULL,
                summary = NULL,
                tags = NULL,
                fact_card = NULL,
                updated_at = datetime('now')
            WHERE deleted = 0
              AND content_type = 'image'
            """
        )
        return int(cur.rowcount or 0)


def _restart_later() -> None:
    def _go() -> None:
        time.sleep(0.6)
        subprocess.run(
            [
                "systemctl",
                "restart",
                "marvinos-ranker.service",
                "marvinos-context-builder.service",
                "marvinos-indexer.service",
                "marvinos-rag-indexer.service",
                "marvinos-vision-indexer.service",
                "marvinos-file-api.service",
            ],
            check=False,
        )

    threading.Thread(target=_go, daemon=True).start()


def _fleet_members() -> list[dict[str, Any]]:
    try:
        from marvinos_common import fleet_roster
    except Exception:
        return []
    node = fleet_roster.load_node() or {}
    token = str(node.get("token") or "")
    me = str(node.get("node_id") or "")
    if not token:
        return []
    rows = []
    for member in fleet_roster.load_members(active_only=True):
        node_id = str(member.get("node_id") or "")
        url = str(member.get("url") or "").rstrip("/")
        if not url or (me and node_id == me):
            continue
        rows.append(
            {
                "node_id": node_id,
                "name": str(member.get("name") or url),
                "url": url,
                "token": token,
            }
        )
    return rows


def _fanout(path: str, body: dict[str, Any], *, timeout: float) -> list[dict[str, Any]]:
    from marvinos_common import fleet_roster

    results = []
    for member in _fleet_members():
        row = {"name": member["name"], "url": member["url"], "ok": False, "detail": ""}
        try:
            with httpx.Client(
                timeout=timeout,
                verify=fleet_roster.peer_ssl_verify(member["url"]),
            ) as client:
                resp = client.post(
                    f"{member['url']}{path}",
                    headers={"Authorization": f"Bearer {member['token']}"},
                    json=body,
                )
            if resp.status_code == 200:
                row["ok"] = True
            else:
                row["detail"] = (resp.text or f"HTTP {resp.status_code}")[:240]
        except Exception as exc:
            row["detail"] = str(exc)[:240]
        results.append(row)
    return results


def list_models() -> dict[str, Any]:
    return {
        "roles": public_roles(),
        "models": _catalog(),
        "fleet": bool(_fleet_members()),
    }


def pull_model(req: ModelPullRequest) -> dict[str, Any]:
    model = normalize_model_name(req.model)
    _pull_local(model)
    fleet = []
    if req.fleet:
        fleet = _fanout("/peer/models/pull", {"model": model, "fleet": False}, timeout=900.0)
    return {"status": "pulled", "model": model, "fleet": fleet, "models": _catalog()}


def apply_model(req: ModelApplyRequest) -> dict[str, Any]:
    role = str(req.role or "").strip()
    spec = role_spec(role)
    model = normalize_model_name(req.model)
    current = current_role_models().get(role) or spec["default"]
    warning = rebuild_warning(role)
    if model == current:
        return {"status": "unchanged", "role": role, "model": model, "roles": public_roles()}
    if warning and not req.confirm_rebuild:
        raise HTTPException(status_code=409, detail=warning)
    if not _model_present(model):
        _pull_local(model)
    write_role_model(role, model)
    rebuilt = 0
    kind = spec.get("rebuild") or ""
    if kind == "rag":
        _delete_rag_collection()
        rebuilt = _requeue_rag()
    elif kind == "vision":
        rebuilt = _requeue_vision()
    fleet = []
    if req.fleet:
        fleet = _fanout(
            "/peer/models/apply",
            {
                "role": role,
                "model": model,
                "confirm_rebuild": True,
                "fleet": False,
            },
            timeout=900.0,
        )
    _restart_later()
    failed = [row["name"] for row in fleet if not row.get("ok")]
    return {
        "status": "applied",
        "role": role,
        "model": model,
        "previous": current,
        "rebuild": kind,
        "requeued": rebuilt,
        "fleet": fleet,
        "fleet_failed": failed,
        "roles": public_roles(),
    }


def register_model_routes(app: FastAPI, *, repo) -> None:
    global _REPO
    _REPO = repo
    @app.get("/ops/models")
    def ops_list_models() -> dict[str, Any]:
        return list_models()

    @app.post("/ops/models/pull")
    def ops_pull_model(req: ModelPullRequest) -> dict[str, Any]:
        try:
            return pull_model(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ops/models/apply")
    def ops_apply_model(req: ModelApplyRequest) -> dict[str, Any]:
        try:
            return apply_model(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/ops/models/receive-status")
    def ops_models_receive_status() -> dict[str, Any]:
        return list_models()

    @app.post("/ops/models/receive-pull")
    def ops_models_receive_pull(req: ModelPullRequest) -> dict[str, Any]:
        req.fleet = False
        try:
            return pull_model(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ops/models/receive-apply")
    def ops_models_receive_apply(req: ModelApplyRequest) -> dict[str, Any]:
        req.fleet = False
        req.confirm_rebuild = True
        try:
            return apply_model(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
