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

from marvinos_common.access import get_current_principal
from model_library import (
    _read_cache,
    annotate_library,
    fits_gpu,
    library_models,
)


class ModelApplyRequest(BaseModel):
    role: str = Field(..., min_length=1, max_length=32)
    model: str = Field(..., min_length=1, max_length=120)
    confirm_rebuild: bool = False
    fleet: bool = True


class ModelPullRequest(BaseModel):
    model: str = Field(..., min_length=1, max_length=120)
    fleet: bool = True


class DeepDefaultRequest(BaseModel):
    model: str = Field(..., min_length=1, max_length=300)


class LibraryInstallRequest(BaseModel):
    model: str = Field(..., min_length=1, max_length=160)
    engine: str = Field(default="ollama", max_length=32)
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


def _uid() -> int | None:
    principal = get_current_principal()
    return int(principal.uid) if principal is not None else None


def _standard_vram(*, fleet: bool = True) -> int:
    """VRAM of the GPU that runs standard models; thin clients use a fleet peer's."""
    import deep_fleet
    import deep_models

    vram = deep_models.vram_bytes()
    if vram or not fleet:
        return vram
    try:
        return int(max((float(p.get("vram_mib") or 0) for p in deep_fleet.peers()), default=0)) * 1024 * 1024
    except Exception:
        return 0


def _standard_models(vram: int) -> list[dict[str, Any]]:
    rows = []
    for row in _catalog():
        item = dict(row)
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if not fits_gpu(size, vram):
            item["too_large"] = True
        rows.append(item)
    return rows


def _deepthink_state() -> dict[str, Any]:
    import deep_models
    import deep_thinking

    try:
        supported = deep_models.supported()
        rows = deep_thinking.fleet_models(_uid())
    except Exception:
        supported, rows = False, []
    models = [
        {
            "id": str(row.get("id") or ""),
            "name": str(row.get("name") or row.get("id") or ""),
            "label": str(row.get("label") or row.get("name") or row.get("id") or ""),
            "size": int(row.get("size") or 0),
            "peer": str(row.get("peer") or ""),
        }
        for row in rows
    ]
    default = deep_thinking.default_model(rows) if rows else ""
    chosen = next((m["id"] for m in models if default in {m["id"], m["name"]}), "")
    return {
        "supported": supported,
        "engine_installed": deep_models.engine_installed() if supported else False,
        "configured": deep_models.configured(),
        "installing": deep_models.status()["state"] == "running",
        "models": models,
        "default": chosen,
    }


def list_models(*, fleet: bool = True) -> dict[str, Any]:
    vram = _standard_vram(fleet=fleet)
    data: dict[str, Any] = {
        "roles": public_roles(),
        "models": _standard_models(vram),
        "conventional_vram_bytes": vram,
        "fleet": bool(_fleet_members()),
    }
    if fleet:
        data["deepthink"] = _deepthink_state()
    return data


def set_deepthink_default(req: DeepDefaultRequest) -> dict[str, Any]:
    import deep_models
    import deep_thinking

    wanted = req.model.strip()
    row = next((r for r in deep_thinking.fleet_models(_uid()) if wanted in {r.get("id"), r.get("name")}), None)
    if row is None:
        raise HTTPException(status_code=400, detail=f"{wanted} is not on the DeepThink list")
    deep_models.set_default(str(row.get("id")))
    return _deepthink_state()


def list_library(*, refresh: bool = False) -> dict[str, Any]:
    vram = _standard_vram()
    installed_ollama = {str(row.get("name") or "") for row in _catalog() if row.get("name")}
    try:
        rows = library_models(refresh=refresh)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not query the model library: {exc}") from exc
    models = annotate_library(rows, installed_ollama=installed_ollama, vram_bytes=vram)
    return {
        "models": models,
        "conventional_vram_bytes": vram,
        "count": len(models),
    }


def install_library_model(req: LibraryInstallRequest) -> dict[str, Any]:
    engine = str(req.engine or "ollama").strip().lower() or "ollama"
    model = str(req.model or "").strip()
    if engine == "magnitude":
        raise HTTPException(status_code=400, detail="Add Magnitude models from the DeepThink models list")
    if engine != "ollama":
        raise HTTPException(status_code=400, detail="Unknown model engine")
    cached = (_read_cache() or {}).get("models") or []
    known = next((r for r in cached if isinstance(r, dict) and r.get("name") == model), None)
    if known and not fits_gpu(int(known.get("size") or 0), _standard_vram()):
        raise HTTPException(
            status_code=400,
            detail=f"{model} is too large for this GPU. Choose a DeepThink model instead.",
        )
    pull = ModelPullRequest(model=model, fleet=req.fleet)
    result = pull_model(pull)
    result["engine"] = "ollama"
    return result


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

    @app.post("/ops/models/deepthink-default")
    def ops_deepthink_default(req: DeepDefaultRequest) -> dict[str, Any]:
        return set_deepthink_default(req)

    @app.get("/ops/models/library")
    def ops_list_library(refresh: bool = False) -> dict[str, Any]:
        return list_library(refresh=refresh)

    @app.post("/ops/models/library/install")
    def ops_install_library_model(req: LibraryInstallRequest) -> dict[str, Any]:
        try:
            return install_library_model(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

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
        return list_models(fleet=False)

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
