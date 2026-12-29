from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, PrivateAttr
from starlette.responses import Response

# Prefer on-disk common over a stale venv site-packages copy.
_COMMON_ROOT = Path(__file__).resolve().parents[1] / "common"
if _COMMON_ROOT.is_dir():
    sys.path.insert(0, str(_COMMON_ROOT))

from marvinos_common.access import (
    AccessPrincipal,
    get_current_principal,
    home_dir_for_username,
    path_is_foreign_home,
    principal_is_admin,
    reset_current_principal,
    set_current_principal,
    user_can_read_path,
)
from marvinos_common.dictation_flag import dictation_active
from marvinos_common.config import get_settings
from marvinos_common.db import FSIRepository, utc_now
from marvinos_common import gpu_session
from marvinos_common import peer_links
from marvinos_common.local_auth import (
    TOKEN_HEADER,
    TOKEN_QUERY,
    load_local_api_token,
    query_token_allowed,
    token_matches,
    token_readable_by_user,
)
from marvinos_common.peercred import (
    file_api_sock_path,
    install_sock_permissions,
    is_service_proxy,
    peercred_from_request,
)
from marvinos_common.peer_trust import PeerTrustError, pin_provider_ca, trust_env_lines
from marvinos_common.token_engine import ScheduledClient
from marvinos_common.fs_health_scan import current_scan_state, start_scan
from marvinos_common.snapshots import (
    SnapshotError,
    browse_snapshot,
    delete_snapshot,
    load_config as load_snapshot_config,
    overview as snapshot_overview,
    prune as prune_snapshots,
    restore_snapshot_file,
    save_config as save_snapshot_config,
    start_create_async,
    start_restore_async,
)
from marvinos_common.exclusion_store import (
    exclusions_file,
    load_exclusion_paths,
    rag_membership,
    save_exclusion_paths,
    set_paths_excluded,
)
from marvinos_common.util import setup_logging

settings = get_settings()
settings.ensure_dirs()
log = setup_logging(settings.logs_dir, "file_api")
repo = FSIRepository(settings.db_path)
# Native/CPU hosts often need long windows for RAG embed + rank + answer.
# Prefer role-ranked endpoints (e.g. RTX 3090 for text) over the bare primary
# URL, which may be a smaller RAG-only card on multi-GPU hosts.
# Ask/search re-rank on every call through the engine-neutral scheduler.
ollama = ScheduledClient(role="text")
ollama_rag = ScheduledClient(role="rag")

app = FastAPI(title="MarvinOS File API", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)
# Loopback-only API: browsers reach it via the PAM-authenticated Web Console proxy,
# not cross-origin. Do not advertise CORS * (avoids casual browser abuse of the token).
app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


@app.on_event("startup")
def _fix_unix_socket_permissions() -> None:
    """Ensure /run/marvinos/file-api.sock is 0660 root:marvinos after bind."""
    install_sock_permissions(file_api_sock_path())
    try:
        peer_links.purge_pairwise_leftovers()
    except Exception:
        pass

_PUBLIC_PATHS = {
    "/health",
    "/config/public",
}

_LOCAL_API_TOKEN = load_local_api_token()


def _client_is_loopback(request: Request) -> bool:
    """True for Unix-socket callers (peercred) or classic TCP loopback (tests only)."""
    if peercred_from_request(request) is not None:
        return True
    host = (request.client.host if request.client else "") or ""
    return host in {"127.0.0.1", "::1", "localhost", "unix", "testclient"}


def _extract_local_token(request: Request) -> str:
    header = (request.headers.get(TOKEN_HEADER) or "").strip()
    if header:
        return header
    auth = (request.headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    # Query tokens are only accepted on safe GET media paths (no /ops, no mutations).
    if query_token_allowed(request.method, request.url.path):
        return (request.query_params.get(TOKEN_QUERY) or "").strip()
    return ""


def _request_has_local_token(request: Request) -> bool:
    if not _LOCAL_API_TOKEN:
        return False
    return token_matches(_extract_local_token(request), _LOCAL_API_TOKEN)


def _parse_principal_from_headers(request: Request) -> AccessPrincipal | None:
    """Legacy / service-proxy identity from X-MarvinOS-* headers (never trust for humans)."""
    uid_raw = (request.headers.get("x-marvinos-uid") or "").strip()
    user_raw = (request.headers.get("x-marvinos-user") or "").strip()
    uid: int | None = None
    if uid_raw:
        try:
            uid = int(uid_raw)
        except ValueError:
            return None
    # Never accept spoofed root via headers (ops bind to token-ACL users instead).
    if uid == 0:
        return None
    return AccessPrincipal.resolve(uid=uid, username=user_raw or None, gids=None)


def _parse_principal(request: Request) -> AccessPrincipal | None:
    if not _client_is_loopback(request):
        return None
    cred = peercred_from_request(request)
    if cred is not None:
        # Service proxy (Web Console as User=marvinos): trust PAM session headers.
        if is_service_proxy(cred):
            return _parse_principal_from_headers(request)
        # Human Unix-socket caller: force identity from SO_PEERCRED; ignore headers.
        if cred.uid == 0:
            return None
        return AccessPrincipal.resolve(uid=cred.uid, username=None, gids=None)
    # No peercred: only allow header identity for Starlette TestClient / explicit test harness.
    host = (request.client.host if request.client else "") or ""
    if host == "testclient":
        return _parse_principal_from_headers(request)
    # TCP or unknown transport without peercred cannot assert identity.
    return None


def _path_is_public(path: str) -> bool:
    return path in _PUBLIC_PATHS or path.startswith("/docs") or path.startswith("/redoc")


def _path_requires_identity(path: str) -> bool:
    if _path_is_public(path):
        return False
    # Status/load are operational; file payloads are not exposed there.
    if path in {
        "/status",
        "/system/load",
        "/system/worker-activity",
        "/system/ops-insights",
        "/system/ops-log-health",
        "/system/ops-log-health/clear",
        "/system/logs",
        "/system/drive-health",
        "/system/drive-health/silence",
        "/system/drive-health/silence-all",
    }:
        return False
    return True


def _service_snapshot_receive_path(path: str) -> bool:
    """Peer gateway may stage a fleet snapshot receive without a desktop login."""
    return path in {
        "/ops/snapshots/receive-capability",
        "/ops/snapshots/receive-apply",
        "/ops/models/receive-status",
        "/ops/models/receive-pull",
        "/ops/models/receive-apply",
        "/ops/deep-thinking/receive-status",
        "/ops/deep-thinking/receive-run",
    }


def _path_requires_admin(path: str) -> bool:
    """Host-management routes that must not be callable by arbitrary local users."""
    if path.startswith("/ops/"):
        return True
    return path in {
        "/system/ops-insights",
        "/system/ops-log-health",
        "/system/ops-log-health/clear",
        "/system/logs",
        "/system/drive-health",
        "/system/drive-health/silence",
        "/system/drive-health/silence-all",
    }


@app.middleware("http")
async def user_access_middleware(request: Request, call_next) -> Response:
    if request.method.upper() != "OPTIONS" and not _path_is_public(request.url.path):
        if not _LOCAL_API_TOKEN:
            return JSONResponse(
                {
                    "detail": (
                        "Local API token is not configured "
                        "(/etc/marvinos/local-api.token); re-run sudo marvinos-setup"
                    )
                },
                status_code=503,
            )
        if not _client_is_loopback(request) or not _request_has_local_token(request):
            return JSONResponse(
                {
                    "detail": (
                        "Local API token required "
                        f"(header {TOKEN_HEADER}; query {TOKEN_QUERY} only on GET media)"
                    )
                },
                status_code=401,
            )

    principal = _parse_principal(request) if settings.enforce_user_access else None
    token = set_current_principal(principal)
    lease_token = gpu_session.bind_request_lease(
        request.headers.get(gpu_session.LEASE_HEADER)
    )
    try:
        cred = peercred_from_request(request)
        service_receive = (
            is_service_proxy(cred)
            and _service_snapshot_receive_path(request.url.path)
        )
        if (
            settings.enforce_user_access
            and principal is None
            and request.method.upper() != "OPTIONS"
            and _path_requires_identity(request.url.path)
            and not service_receive
        ):
            return JSONResponse(
                {
                    "detail": (
                        "OS user identity required "
                        "(Unix-socket SO_PEERCRED, or PAM headers via the Web Console)"
                    )
                },
                status_code=401,
            )
        if (
            settings.enforce_user_access
            and request.method.upper() != "OPTIONS"
            and _path_requires_admin(request.url.path)
            and not service_receive
        ):
            if principal is None or not principal_is_admin(principal):
                return JSONResponse(
                    {
                        "detail": (
                            "Administrator privileges required "
                            "(membership in sudo/marvinos-admin)"
                        )
                    },
                    status_code=403,
                )
            # Token file ACL binds /ops to the desktop user setup authorized —
            # prevents a stolen token + spoofed sudo identity from working.
            if not token_readable_by_user(principal.username):
                return JSONResponse(
                    {
                        "detail": (
                            "Administrator identity is not authorized for the "
                            "local API token (token ACL / owner mismatch)"
                        )
                    },
                    status_code=403,
                )
        return await call_next(request)
    finally:
        gpu_session.reset_request_lease(lease_token)
        reset_current_principal(token)


def _path_for_access_check(db_path: str) -> str:
    """Prefer a path that exists in this process (host path natively, mount path in Docker)."""
    import os

    host = str(to_host_path(db_path))
    if os.path.lexists(host):
        return host
    if os.path.lexists(db_path):
        return db_path
    return host


def _principal_may_read(db_path: str) -> bool:
    if not settings.enforce_user_access:
        return True
    principal = get_current_principal()
    if principal is None:
        return False
    return user_can_read_path(_path_for_access_check(db_path), principal)


def _require_path_access(db_path: str) -> None:
    if not _principal_may_read(db_path):
        raise HTTPException(status_code=403, detail="Forbidden for current user")


def _filter_hits_for_user(hits: list[SearchHit]) -> list[SearchHit]:
    if not settings.enforce_user_access:
        return hits
    return [h for h in hits if _principal_may_read(h.path)]


def _normalize_restrict_path(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    if not text.startswith("/"):
        raise HTTPException(status_code=400, detail="restrict_path must be an absolute path")
    path = os.path.normpath(text)
    if path == "/":
        raise HTTPException(status_code=400, detail="restrict_path cannot be the filesystem root")
    _require_path_access(path)
    return path


def _restrict_is_directory(path: str) -> bool:
    try:
        if Path(to_host_path(path)).is_dir():
            return True
    except OSError:
        pass
    return repo.path_has_indexed_children(path)


def _path_in_restrict_scope(path: str, restrict_path: str, *, directory: bool) -> bool:
    candidate = os.path.normpath(path or "")
    root = os.path.normpath(restrict_path)
    if not directory:
        return candidate == root
    return candidate == root or candidate.startswith(root.rstrip("/") + "/")


def _filter_hits_for_restrict_path(
    hits: list[SearchHit], restrict_path: str | None
) -> list[SearchHit]:
    if not restrict_path:
        return hits
    directory = _restrict_is_directory(restrict_path)
    return [
        hit
        for hit in hits
        if _path_in_restrict_scope(hit.path, restrict_path, directory=directory)
        or (
            hit.host_path
            and _path_in_restrict_scope(hit.host_path, restrict_path, directory=directory)
        )
    ]


class SearchHit(BaseModel):
    id: int | None = None
    path: str
    host_path: str | None = None
    filename: str
    mime_type: str | None = None
    size: int | None = None
    modified_time: str | None = None
    document_date: str | None = None
    summary: str | None = None
    fact_card: str | None = None
    tags: list[str] | None = None
    content_type: str | None = None
    processing_status: str | None = None
    sha256: str | None = None
    hidden_duplicate: bool | None = None
    sources: list[str] = Field(default_factory=list)
    fts_score: float | None = None
    rag_score: float | None = None
    relevance_score: float | None = None
    rationale: str | None = None
    selected: bool | None = None
    snippet: str | None = None
    host_id: str | None = None
    host_name: str | None = None


def _hit_from_record(rec: Any, *, sources: list[str] | None = None, fts_score: float | None = None) -> SearchHit:
    tags = json.loads(rec.tags) if rec.tags else None
    return SearchHit(
        id=rec.id,
        path=rec.path,
        filename=rec.filename,
        mime_type=rec.mime_type,
        size=rec.size,
        modified_time=rec.modified_time,
        document_date=getattr(rec, "document_date", None),
        summary=rec.summary,
        fact_card=getattr(rec, "fact_card", None),
        tags=tags,
        content_type=rec.content_type,
        processing_status=rec.processing_status,
        sha256=rec.sha256,
        hidden_duplicate=bool(getattr(rec, "hidden_duplicate", 0)),
        sources=sources or ["fsi"],
        fts_score=fts_score,
    )


def to_host_path(path: str) -> str:
    from marvinos_common.config import container_path_to_host

    return str(container_path_to_host(path, settings))


def _fs_diagnostics(path: str) -> dict[str, Any]:
    """Live filesystem ownership / rights / size for diagnostics."""
    import grp
    import os
    import pwd
    import stat as stat_mod
    from datetime import datetime, timezone

    p = Path(path)
    info: dict[str, Any] = {
        "path": str(p),
        "exists": False,
        "is_file": False,
        "is_dir": False,
        "readable": False,
        "writable": False,
    }
    try:
        if not p.exists():
            info["error"] = "missing on disk"
            return info
        st = p.stat()
        mode = st.st_mode
        owner = str(st.st_uid)
        group = str(st.st_gid)
        try:
            owner = pwd.getpwuid(st.st_uid).pw_name
        except KeyError:
            pass
        try:
            group = grp.getgrgid(st.st_gid).gr_name
        except KeyError:
            pass
        mode_writable = bool(stat_mod.S_IMODE(mode) & stat_mod.S_IWUSR)
        info.update(
            {
                "exists": True,
                "is_file": p.is_file(),
                "is_dir": p.is_dir(),
                "size_bytes": int(st.st_size),
                "mode_octal": oct(stat_mod.S_IMODE(mode)),
                "permissions": stat_mod.filemode(mode),
                "uid": int(st.st_uid),
                "gid": int(st.st_gid),
                "owner": owner,
                "group": group,
                "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                .replace(microsecond=0)
                .isoformat(),
                "ctime": datetime.fromtimestamp(st.st_ctime, tz=timezone.utc)
                .replace(microsecond=0)
                .isoformat(),
                "inode": int(st.st_ino),
                "readable": os.access(p, os.R_OK),
                # Mode bit on the inode (what the host file allows).
                "mode_writable": mode_writable,
                # Effective write from this container (often false on :ro mounts).
                "writable": os.access(p, os.W_OK),
            }
        )
    except OSError as exc:
        info["error"] = str(exc)[:300]
    return info


def _enrich_file_record(rec: Any) -> dict[str, Any]:
    data = rec.to_dict()
    data["host_path"] = to_host_path(rec.path)
    data["fs"] = _fs_diagnostics(str(data["host_path"]))
    entities: list[dict[str, Any]] = []
    if rec.id:
        try:
            entities = repo.list_visual_entities_for_file(int(rec.id))
        except Exception as exc:
            data["visual_entities_error"] = str(exc)[:200]
    data["visual_entities"] = [
        {
            "entity_id": e.get("entity_id"),
            "kind": e.get("kind"),
            "label": e.get("label"),
            "quality": e.get("quality"),
        }
        for e in entities
    ]
    data["visual_entity_count"] = len(entities)
    return data


def enrich_hit(hit: SearchHit) -> SearchHit:
    hit.host_path = to_host_path(hit.path)
    return hit


class SearchResponse(BaseModel):
    query: str
    mode: str
    results: list[SearchHit]
    selected_paths: list[str] = Field(default_factory=list)
    context: str | None = None
    candidate_count: int = 0
    match_count: int = 0
    needs_narrowing: bool = False
    narrow_question: str = ""


class RebuildRequest(BaseModel):
    mode: Literal["fsi", "rag", "both"] = "fsi"


class IndexingPauseRequest(BaseModel):
    paused: bool


class GpuSessionRequest(BaseModel):
    action: Literal["acquire", "refresh", "release", "status"] = "status"
    owner: str = ""
    reason: str = ""
    lease_id: str = ""
    ttl_sec: float | None = None


class SnapshotCreateRequest(BaseModel):
    comment: str = ""


class SnapshotConfigRequest(BaseModel):
    schedule_enabled: bool | None = None
    schedule: Literal["hourly", "daily", "weekly"] | None = None
    hour: int | None = Field(default=None, ge=0, le=23)
    keep: int | None = Field(default=None, ge=1, le=365)
    keep_received: int | None = Field(default=None, ge=1, le=365)
    space_cap_percent: int | None = Field(default=None, ge=1, le=90)
    send_peer_id: str | None = None
    send_mode: Literal["auto", "full", "incremental"] | None = None


class SnapshotFileRestoreRequest(BaseModel):
    path: str
    dest: str | None = None
    overwrite: bool = False


class IndexerServicesRequest(BaseModel):
    action: Literal["restart", "start", "stop", "status"] = "restart"
    unpause: bool = True


class ReprocessRequest(BaseModel):
    path: str | None = None
    prompt_name: str | None = None
    mode: Literal["leak_cleanup", "fact_card_refresh", "vision_refresh"] | None = None


class FailedQueueItemRef(BaseModel):
    source: Literal["job", "file_processing", "file_rag"]
    job_id: int | None = None
    file_id: int | None = None
    path: str | None = None


class FailedQueueReprocessRequest(BaseModel):
    all: bool = False
    items: list[FailedQueueItemRef] = Field(default_factory=list)


class FailedQueueAckRequest(BaseModel):
    all: bool = False
    items: list[FailedQueueItemRef] = Field(default_factory=list)


class PeerAllowRequest(BaseModel):
    name: str = ""
    host: str = ""
    ttl: int = 600
    port: int = 8443


class PeerJoinRequest(BaseModel):
    provider: str
    code: str
    # Thin client only: add this host's GPUs as an extra link without making it the
    # primary provider (Qdrant/Whisper/TTS stay with the current one).
    gpu_only: bool = False
    fingerprint: str = ""
    trust_first_use: bool = False


class PeerLinkUseRequest(BaseModel):
    target: str
    use_gpu: bool = True


class PeerRevokeRequest(BaseModel):
    target: str


class ExclusionsUpdateRequest(BaseModel):
    paths: list[str] = Field(default_factory=list)
    restart_indexers: bool = True


class ExclusionPathRequest(BaseModel):
    paths: list[str] = Field(default_factory=list)
    path: str = ""
    excluded: bool = True
    restart_indexers: bool = True


class OllamaEndpointsUpdateRequest(BaseModel):
    local: dict[str, bool] = Field(default_factory=lambda: {"text": True, "rag": True, "vision": True})
    local_name: str = ""
    extras: list[dict[str, Any]] = Field(default_factory=list)
    gpus: list[dict[str, Any]] | None = None
    apply_and_restart: bool = True


class OpenFileRequest(BaseModel):
    path: str


_INTENT_WORDS = frozenset(
    {
        "skill",
        "skills",
        "expertise",
        "expert",
        "experts",
        "specialize",
        "specializes",
        "specialized",
        "specialization",
        "experience",
        "experiences",
        "professional",
        "profession",
        "career",
        "employment",
        "employer",
        "employers",
        "background",
        "qualification",
        "qualifications",
        "strength",
        "strengths",
        "resume",
        "resumes",
        "cv",
        "vitae",
        "bio",
        "biography",
        "about",
        "work",
        "worked",
        "works",
        "working",
        "job",
        "jobs",
        "role",
        "roles",
        "title",
        "titles",
        "education",
        "health",
        "healthy",
        "medical",
        "medicine",
        "insurance",
        "diagnosis",
        "condition",
        "conditions",
        "history",
        "summary",
        "overview",
        "profile",
        "contact",
        "phone",
        "email",
        "list",
        "show",
        "find",
        "tell",
        "give",
        "kind",
        "kinds",
        "type",
        "types",
        "voices",
        "that",
        "has",
        "have",
        "had",
        "been",
        "being",
        "done",
        "doing",
        "ell",
        "get",
        "know",
        "info",
        "information",
        "detail",
        "details",
        "picture",
        "pictures",
        "photo",
        "photos",
        "image",
        "images",
        "pic",
        "pics",
        "thumbnail",
        "thumbnails",
        "screenshot",
        "screenshots",
        "song",
        "songs",
        "music",
        "audio",
        "track",
        "tracks",
        "album",
        "playlist",
        "podcast",
        "mp3",
        "video",
        "videos",
        "movie",
        "movies",
        "clip",
        "clips",
        "film",
        "from",
        "with",
        "that",
        "have",
        "has",
        "containing",
        "you",
        "your",
        "yours",
        "we",
        "us",
        "ours",
        "something",
        "anything",
        "everything",
        "someone",
        "anyone",
        "really",
        "actually",
        "maybe",
        "perhaps",
        "there",
        "here",
        "area",
        "areas",
        "currently",
        "current",
        "invoice",
        "invoices",
        "receipt",
        "receipts",
        "statement",
        "statements",
        "document",
        "documents",
        "file",
        "files",
        "where",
        "does",
        "what",
        "which",
        "when",
        "why",
        "how",
        "are",
        "is",
        "was",
        "were",
        "any",
        "some",
    }
)

# Pronouns / anaphora — never treat as search subjects; resolve from history instead.
_PRONOUN_WORDS = frozenset(
    {
        "he",
        "she",
        "they",
        "him",
        "her",
        "his",
        "hers",
        "their",
        "theirs",
        "them",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "who",
        "whom",
        "whose",
    }
)

_CODE_EXTS = frozenset(
    {
        "pl",
        "pm",
        "py",
        "js",
        "ts",
        "jsx",
        "tsx",
        "java",
        "c",
        "cc",
        "cpp",
        "h",
        "hpp",
        "cs",
        "go",
        "rs",
        "rb",
        "php",
        "sh",
        "bash",
        "zsh",
        "ps1",
        "bat",
        "cmd",
        "sql",
        "xml",
        "json",
        "yml",
        "yaml",
        "toml",
        "ini",
        "cfg",
        "conf",
        "css",
        "scss",
        "less",
        "html",
        "htm",
    }
)


def _query_content_tokens(query: str) -> list[str]:
    """Content tokens for matching (stopwords stripped, length >= 3)."""
    from marvinos_common.db import _fts_tokens

    return [t for t in _fts_tokens(query) if len(t) >= 3]


def _subject_tokens(query: str) -> list[str]:
    """Tokens that identify the subject (e.g. john, vincent), not question intent."""
    return [
        t
        for t in _query_content_tokens(query)
        if t not in _INTENT_WORDS and t not in _PRONOUN_WORDS
    ]


# Topical facets: if the user asks about these, sticky context must mention them
# (or we re-search). Broader than "who is X" identity overlap on a name alone.
_TOPIC_FACET_WORDS = frozenset(
    {
        "ethic",
        "ethics",
        "ethical",
        "belief",
        "beliefs",
        "believe",
        "believes",
        "believed",
        "value",
        "values",
        "religion",
        "religious",
        "faith",
        "philosophy",
        "philosophical",
        "politics",
        "political",
        "opinion",
        "opinions",
        "morale",
        "morals",
        "moral",
        "principle",
        "principles",
        "ideology",
        "salary",
        "compensation",
        "wage",
        "wages",
        "hobby",
        "hobbies",
        "family",
        "spouse",
        "marriage",
        "children",
        "skill",
        "skills",
        "expertise",
        "expert",
        "experts",
        "specialize",
        "specializes",
        "specialized",
        "specialization",
        "experience",
        "experiences",
        "professional",
        "profession",
        "career",
        "employment",
        "employer",
        "employers",
        "education",
        "background",
        "qualification",
        "qualifications",
        "strength",
        "strengths",
        "certification",
        "certifications",
        "license",
        "licenses",
        "publication",
        "publications",
        "patent",
        "patents",
        "award",
        "awards",
        "hobby",
        "volunteer",
        "volunteering",
        "security",
        "clearance",
        "health",
        "healthy",
        "medical",
        "medicine",
        "insurance",
        "diagnosis",
        "diagnoses",
        "condition",
        "conditions",
        "treatment",
        "therapy",
        "illness",
        "disease",
    }
)

# Soft ask verbs / fillers — not facets and not entity names.
_ASK_FILLER_WORDS = frozenset(
    {
        "what",
        "whats",
        "which",
        "when",
        "where",
        "why",
        "how",
        "does",
        "did",
        "do",
        "is",
        "are",
        "was",
        "were",
        "can",
        "could",
        "would",
        "should",
        "please",
        "more",
        "else",
        "also",
        "another",
        "other",
        "into",
        "onto",
        "than",
        "then",
        "just",
        "like",
        "versus",
        "vs",
    }
)


def _facet_tokens(query: str) -> list[str]:
    """Aspects the answer must cover (ethics, skills, …), distinct from the entity name."""
    out: list[str] = []
    for t in _query_content_tokens(query):
        tl = t.lower()
        if tl in _PRONOUN_WORDS or tl in _ASK_FILLER_WORDS:
            continue
        if tl in _TOPIC_FACET_WORDS or any(
            tl.startswith(f) or f.startswith(tl) for f in _TOPIC_FACET_WORDS if len(f) >= 4
        ):
            out.append(tl)
    # De-dupe preserving order
    seen: set[str] = set()
    uniq: list[str] = []
    for t in out:
        if t not in seen:
            seen.add(t)
            uniq.append(t)
    return uniq


def _entity_tokens(query: str) -> list[str]:
    """Named subject tokens with facet words removed (john, vincent — not ethics)."""
    facets = set(_facet_tokens(query))
    return [t for t in _subject_tokens(query) if t not in facets]


def _token_mentions(token: str, haystack: str) -> bool:
    """Substring match with light stemming (ethic↔ethics, believe↔belief)."""
    t = (token or "").lower()
    h = (haystack or "").lower()
    if not t or not h:
        return False
    if t in h:
        return True
    if len(t) >= 5 and t.endswith("s") and t[:-1] in h:
        return True
    if len(t) >= 4 and (t + "s") in h:
        return True
    if len(t) >= 5 and t.endswith("ed") and t[:-2] in h:
        return True
    if len(t) >= 5 and t.endswith("es") and t[:-2] in h:
        return True
    return False


def _context_covers_question(context: str, question: str) -> bool:
    """True when kept context can answer this question without a new corpus search.

    - Pronoun / \"tell me more\" follow-ups (no entity, no facet) may keep context.
    - Named entities in the question must appear in the kept window.
    - Topical facets (ethics, skills, salary, …) must also appear; otherwise we
      re-search so a bio dump is not reused for an uncovered angle.
    """
    haystack = (context or "").lower()
    if not haystack.strip():
        return False
    entity = [t.lower() for t in _entity_tokens(question) if len(t) > 2]
    facets = _facet_tokens(question)
    if entity:
        if len(entity) >= 2:
            if not _name_tokens_in_text(entity, haystack):
                # Fall back: every entity token present somehow
                if not all(_token_mentions(t, haystack) for t in entity):
                    return False
        elif not _token_mentions(entity[0], haystack):
            return False
    if facets:
        return any(_token_mentions(f, haystack) for f in facets)
    return True


def _subjects_from_history(history: list[AskHistoryTurn] | None) -> list[str]:
    """Best subject tokens from prior user turns (newest first)."""
    if not history:
        return []
    for turn in reversed(list(history)):
        if getattr(turn, "role", None) != "user":
            continue
        toks = _subject_tokens(turn.content or "")
        if toks:
            return toks
    return []


def _effective_subject_tokens(
    query: str, history: list[AskHistoryTurn] | None = None
) -> list[str]:
    """Subject for this turn: question subjects, else prior conversation subjects."""
    direct = _subject_tokens(query)
    if direct:
        return direct
    return _subjects_from_history(history)


def _name_tokens_in_text(tokens: list[str], text: str) -> bool:
    """Match multi-token names allowing optional short middle initials.

    ``john`` + ``vincent`` matches ``John C. Vincent``, ``john.c.vincent``,
    ``John_Vincent``, and ``john vincent`` — without hardcoding any person.
    Intervening tokens must be short (initials / 1–2 char particles) or absent.
    """
    toks = [t.lower() for t in tokens if t and len(t) >= 2]
    if not toks:
        return False
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    if not words:
        return False
    if len(toks) == 1:
        return toks[0] in words
    # Sliding window: find first token, then consume remaining with optional
    # short fillers between required tokens.
    for i, w in enumerate(words):
        if w != toks[0]:
            continue
        ti = 1
        j = i + 1
        ok = True
        while ti < len(toks):
            # Skip short middle initials / particles (c, j, de, …)
            while j < len(words) and len(words[j]) <= 2 and words[j] != toks[ti]:
                j += 1
            if j >= len(words) or words[j] != toks[ti]:
                ok = False
                break
            ti += 1
            j += 1
        if ok:
            return True
    # Fallback: all tokens present as substrings (underscored filenames etc.)
    blob = (text or "").lower()
    return all(t in blob for t in toks)


def _match_name_tokens(query: str) -> list[str]:
    """Person/entity tokens for matching — facets like expertise stay out."""
    return (
        _entity_tokens(query)
        or [t for t in _subject_tokens(query) if t not in _TOPIC_FACET_WORDS]
        or _subject_tokens(query)
        or _query_content_tokens(query)
    )


def _filename_query_boost(query: str, filename: str) -> float:
    """Fraction of subject tokens that appear in the filename."""
    tokens = _match_name_tokens(query)
    if not tokens:
        tokens = [t for t in re.findall(r"[a-z0-9]+", (query or "").lower()) if len(t) >= 3]
    if not tokens:
        return 0.0
    name = (filename or "").lower()
    if len(tokens) >= 2 and _name_tokens_in_text(tokens, name):
        return 1.0
    hits = sum(1 for t in tokens if t in name)
    return hits / len(tokens)


def _is_strong_filename_hit(hit: SearchHit, query: str) -> bool:
    """True when the filename covers all subject tokens (e.g. john + vincent)."""
    tokens = _match_name_tokens(query)
    if len(tokens) < 2:
        # Single-token subject: require a clear filename hit, not intent-only.
        tokens = _query_content_tokens(query)
        if not tokens:
            return False
        name = (hit.filename or "").lower()
        return any(t in name for t in tokens if t not in _INTENT_WORDS)
    return _name_tokens_in_text(tokens, hit.filename or "")


def _mentions_query_subject(hit: SearchHit, query: str) -> bool:
    """Subject tokens via fact-card subjects/keywords (≥90% fuzzy) or body names.

    Non-media person/topic queries prefer fact-card subjects/keywords — not the
    identity filename line. Media queries may still match filenames.
    """
    tokens = _match_name_tokens(query)
    if not tokens:
        return False
    if _fact_card_subject_hit(hit, query):
        return True
    # Fall back: middle-initial fuzzy across summary/snippet/fact body (not path).
    # Skip filename for non-media so john_vincent_resume.pdf is not a free hit.
    media = bool(_media_content_types_for_query(query))
    parts = [hit.summary or "", hit.snippet or "", hit.fact_card or ""]
    if media:
        parts = [hit.filename or "", hit.path or "", *parts]
    blob = " ".join(parts)
    if len(tokens) >= 2:
        return _name_tokens_in_text(tokens, blob)
    return tokens[0] in blob.lower()


def _looks_like_tabular_file(hit: SearchHit) -> bool:
    name = (hit.filename or "").lower()
    if "." not in name:
        return False
    return name.rsplit(".", 1)[-1] in {"csv", "tsv", "xls", "xlsx", "ods"}


def _looks_like_resume_file(hit: SearchHit) -> bool:
    name = (hit.filename or "").lower()
    return any(tok in name for tok in ("resume", "cv", "curriculum", "vitae"))


_MEDICAL_TOPIC_RE = re.compile(
    r"\b(?:health|medical|doctor|hospital|diagnos|psychiatr|suicid|"
    r"bipolar|medication|therapy|inpatient|hipaa|clinic)\b",
    re.IGNORECASE,
)
_MONEY_TOPIC_RE = re.compile(
    r"\b(?:tax|1099|w-?2|invoice|receipt|payment|salary|income|bank|"
    r"financial|finance|billing|unclaimed|irs|payroll)\b",
    re.IGNORECASE,
)
_CREDENTIAL_TOPIC_RE = re.compile(
    r"\b(?:password|passwd|credential|login|1password|emergency\s+kit|"
    r"secret|api\s*key)\b",
    re.IGNORECASE,
)


def _ask_doc_class(hit: SearchHit) -> str:
    """Coarse document class for dirty-bag demotion (filename/path cues only)."""
    blob = f"{hit.filename or ''} {hit.path or ''}".lower()
    # Social-export / web dumps drown career answers even when a resume is attached.
    if (
        "facebook-" in blob
        or "/your_facebook_activity/" in blob
        or "unclaimed" in blob
        or blob.endswith((".html", ".htm", ".tsx", ".ts", ".js", ".css"))
    ):
        return "noise"
    if _looks_like_resume_file(hit) or "cover.letter" in blob or "cover_letter" in blob:
        if "cover" in (hit.filename or "").lower():
            return "cover_letter"
        return "resume"
    if any(
        tok in blob
        for tok in (
            "password",
            "passwd",
            "emergency kit",
            "emergency_kit",
            "1password emergency",
        )
    ):
        return "credential"
    if any(
        tok in blob
        for tok in ("1095", "marketplace", "health-insurance", "insurance plan")
    ):
        return "insurance"
    if any(tok in blob for tok in ("1099", "w-2", "w2", "tax return", "tax-return")):
        return "tax"
    try:
        from marvinos_common.yaml_doc import looks_like_vendor_doc

        if looks_like_vendor_doc(hit.filename, hit.path):
            return "invoice"
    except Exception:
        if any(
            tok in blob
            for tok in ("invoice", "receipt", "billing", "ez-pay", "kubra", "vzbill")
        ):
            return "invoice"
    # Phone/utility bill filenames (VZBill_…) even when vendor regex misses.
    if re.search(r"\bvzbill\b|\bbill[_\s-]?\d|\b(?:verizon|comcast)_?bill\b", blob):
        return "invoice"
    if any(
        tok in blob
        for tok in (
            "notefordoctor",
            "doctor",
            "medical",
            "hipaa",
            "psychiatr",
            "clinic",
            "treatment plan",
            "treatment_plan",
        )
    ):
        return "clinical"
    # Prompt/templates and SOW drafts drown career answers — treat as noise for Ask.
    name = (hit.filename or "").lower()
    if name in {"retrieval_plan.txt", "answer.txt", "pairwise_rank.txt"} or (
        "/prompts/" in blob and name.endswith(".txt")
    ):
        return "noise"
    # SOW_DDO_PC.pdf uses underscore after SOW — \bsow\b alone misses it.
    if re.search(r"\bsow\b|\bsow[\s_-]|statement[_\s-]?of[_\s-]?work", blob):
        return "noise"
    ct = (hit.content_type or "").lower()
    if ct in {"image", "audio", "video"} or blob.endswith(
        (".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp3", ".mp4", ".mkv", ".wav")
    ):
        return "media"
    if "screenshot" in blob:
        return "media"
    if _looks_like_code_file(hit):
        return "noise"
    return "document"


def _career_topic_query(query: str) -> bool:
    q = (query or "").lower()
    if any(
        w in q
        for w in (
            "professional",
            "profession",
            "expertise",
            "expert",
            "specialize",
            "skill",
            "skills",
            "experience",
            "career",
            "employment",
            "employer",
            "resume",
            "cv",
            "vitae",
            "qualification",
            "strength",
            "job history",
            "work history",
            "work experience",
            "background",
            "current job",
            "current role",
            "current employer",
            "works at",
            "work at",
            "working at",
        )
    ):
        return True
    # "Where does X currently work?" / "Where does X work now?"
    return bool(
        re.search(
            r"\b(?:where\s+does\b.+\bwork|\bcurrently\s+work|"
            r"work(?:s|ing)?\s+now|current(?:ly)?\s+(?:job|role|employer))\b",
            q,
            re.I,
        )
    )


def _insurance_topic_query(query: str) -> bool:
    return bool(
        re.search(
            r"\b(?:insurance|1095|marketplace|premium|coverage\s+plan)\b",
            query or "",
            re.I,
        )
    )


def _hit_entity_blob(hit: SearchHit) -> str:
    return " ".join(
        [
            hit.path or "",
            hit.filename or "",
            hit.summary or "",
            (hit.fact_card or "")[:4_000],
        ]
    ).lower()


def _query_entity_coverage(hit: SearchHit, query: str) -> float:
    """Fraction of distinctive query entities present in the hit (path/body)."""
    tokens = _match_name_tokens(query)
    if not tokens:
        return 0.0
    blob = _hit_entity_blob(hit)
    hits = sum(1 for t in tokens if t in blob)
    return hits / len(tokens)


def _topic_allows_doc_class(
    query: str,
    doc_class: str,
    hit: SearchHit | None = None,
) -> bool:
    """Whether a dirty-bag class may enter Ask context for this question."""
    if doc_class in {"resume", "cover_letter", "document"}:
        return True
    q = query or ""
    if doc_class == "media":
        return bool(_media_content_types_for_query(q))
    if doc_class == "clinical":
        return bool(_MEDICAL_TOPIC_RE.search(q))
    if doc_class == "insurance":
        # Insurance forms are not clinical notes — only when asked about insurance.
        return _insurance_topic_query(q)
    if doc_class in {"tax", "invoice"}:
        # Career/employer asks must not drown in phone bills that merely name the person.
        if _career_topic_query(q) and not _MONEY_TOPIC_RE.search(q):
            return False
        # Money words, or the invoice/statement names an entity from the question
        # (e.g. Tamman invoices when asking what John did for TAMMAN).
        if _MONEY_TOPIC_RE.search(q):
            return True
        return bool(hit is not None and _query_entity_coverage(hit, q) >= 0.5)
    if doc_class == "credential":
        return bool(_CREDENTIAL_TOPIC_RE.search(q))
    if doc_class == "noise":
        return False
    return True


def _ask_class_priority(hit: SearchHit, query: str) -> int:
    """Lower is better when packing Ask sources."""
    cls = _ask_doc_class(hit)
    if not _topic_allows_doc_class(query, cls, hit):
        return 50
    # Org/person entity coverage beats generic class order when the question
    # names a company (TAMMAN invoices over Facebook dumps).
    cov = _query_entity_coverage(hit, query)
    if cov >= 1.0:
        return -1
    if cov >= 0.5:
        return 0
    if _career_topic_query(query) and cls in {"resume", "cover_letter"}:
        return 0
    if bool(_MEDICAL_TOPIC_RE.search(query or "")) and cls == "clinical":
        return 0
    order = {
        "resume": 0,
        "cover_letter": 1,
        "clinical": 2,
        "document": 3,
        "insurance": 4,
        "tax": 5,
        "invoice": 6,
        "credential": 7,
        "media": 8,
        "noise": 9,
    }
    return order.get(cls, 4)


def _hit_content_blob(hit: SearchHit) -> str:
    return "\n".join(
        part
        for part in (hit.fact_card or "", hit.summary or "", hit.snippet or "")
        if part
    )


def _subject_named_resume(hit: SearchHit, query: str) -> bool:
    """Resume/CV whose filename covers the person subject (e.g. John.C.Vincent.resume)."""
    return _looks_like_resume_file(hit) and _is_strong_filename_hit(hit, query)


_RESUME_FILENAME_NOISE = frozenset(
    {
        "resume",
        "cv",
        "curriculum",
        "vitae",
        "final",
        "current",
        "copy",
        "draft",
        "new",
        "old",
        "updated",
        "latest",
        "doc",
        "docx",
        "pdf",
        "odt",
        "rtf",
        "txt",
        "wipro",
        "google",
        "amazon",
        "microsoft",
        "meta",
        "apple",
        "target",
        "version",
        "rev",
        "v1",
        "v2",
        "v3",
    }
)


def _filename_suggests_other_person(hit: SearchHit, query: str) -> bool:
    """True when the filename looks like someone else's named resume (e.g. MikeHelmsResume)."""
    subject = {t.lower() for t in _subject_tokens(query) if len(t) >= 2}
    if len(subject) < 2:
        return False
    stem = Path(hit.filename or hit.path or "").stem.lower()
    tokens = [t for t in re.findall(r"[a-z0-9]+", stem) if len(t) >= 3]
    other = [
        t
        for t in tokens
        if t not in subject and t not in _RESUME_FILENAME_NOISE and not t.isdigit()
    ]
    # Two+ leftover name-like tokens → likely another person's resume.
    return len(other) >= 2


def _resume_identity_matches_subject(hit: SearchHit, query: str) -> bool:
    """True when this resume's owner identity is the query subject (not a mention)."""
    tokens = _subject_tokens(query)
    if len(tokens) < 2:
        return False
    # Owner line is almost always the start of the summary / extracted bio.
    summary_prefix = (hit.summary or "")[:240]
    if summary_prefix and _name_tokens_in_text(tokens, summary_prefix):
        return True
    # llm-v3 identity block: ``subjects: john c. vincent, …`` near the card head.
    fact_head = (hit.fact_card or "")[:800]
    if re.search(
        r"(?is)\[\[section:identity\]\].{0,400}subjects?\s*:\s*[^\n]*"
        + re.escape(tokens[0]),
        fact_head,
    ) and tokens[-1].lower() in fact_head.lower():
        return True
    return False


def _foreign_resume_for_subject(
    hit: SearchHit,
    query: str,
    *,
    have_subject_resume: bool,
) -> bool:
    """Third-party resume that only *mentions* the subject (employer, internship, etc.).

    When a subject-named resume is already in the pool, drop resumes that are clearly
    about someone else (e.g. MikeHelmsResume citing an internship with the subject).
    Do **not** drop the subject's own generically named files (resume-wipro.docx).
    Other-person filenames are always foreign, even before an own resume is found.
    """
    if len(_subject_tokens(query)) < 2:
        return False
    if not _looks_like_resume_file(hit):
        try:
            from marvinos_common.yaml_doc import looks_like_resume_doc

            if not looks_like_resume_doc(hit.filename, hit.path):
                return False
        except Exception:
            return False
    if _is_strong_filename_hit(hit, query) or _is_own_resume_hit(hit, query):
        return False
    # Someone else's named resume (MikeHelmsResume) — always drop for this subject.
    if _filename_suggests_other_person(hit, query):
        return True
    if not have_subject_resume:
        return False
    if _resume_identity_matches_subject(hit, query):
        return False
    # Unnamed resume that never identifies the subject as owner — treat as foreign.
    return True


def _looks_like_code_file(hit: SearchHit) -> bool:
    name = (hit.filename or "").lower()
    if "." in name:
        ext = name.rsplit(".", 1)[-1]
        if ext in _CODE_EXTS:
            return True
    return False


def _prefer_document_hits(hits: list[SearchHit]) -> list[SearchHit]:
    """When both docs and code match a person query, prefer documents."""
    docs = [
        h
        for h in hits
        if (h.content_type or "") in {"document", "text"} or not _looks_like_code_file(h)
    ]
    return docs if docs else hits


def _demote_media_for_person_query(hits: list[SearchHit], query: str) -> list[SearchHit]:
    """For multi-token person/topic queries, prefer documents over songs/images/video.

    Media stays if the user explicitly asked for pictures/songs/videos.
    """
    if _media_content_types_for_query(query):
        return hits
    if len(_subject_tokens(query)) < 2:
        return hits
    docs: list[SearchHit] = []
    other: list[SearchHit] = []
    for h in hits:
        ct = (h.content_type or "").lower()
        if ct in {"document", "text"} or _looks_like_resume_file(h):
            docs.append(h)
        elif ct in {"audio", "video", "image"}:
            other.append(h)
        else:
            docs.append(h)
    return docs + other if docs else hits


def _paths_cover_subject(
    paths: list[str],
    query: str,
    history: list[AskHistoryTurn] | None = None,
) -> bool:
    """True when prior sources are still appropriate for this question.

    Pronoun / intent-only follow-ups (e.g. \"his experience\") keep prior sources.
    Multi-token subjects must appear in prior source filenames, unless the same
    subject was established in chat history (then keep prior sources).
    """
    tokens = _effective_subject_tokens(query, history)
    if len(tokens) < 2:
        return True
    blob = " ".join(Path(p).name for p in paths)
    if _name_tokens_in_text(tokens, blob):
        return True
    # Same person/topic as earlier turns → keep sources even if filenames are terse.
    hist = _subjects_from_history(history)
    if hist and all(t in hist for t in tokens):
        return True
    if hist and all(t in tokens for t in hist):
        return True
    return False


def _fact_card_subject_hit(hit: SearchHit, query: str) -> bool:
    """True when query tokens fuzzy-match fact-card subjects/keywords (≥90%)."""
    from marvinos_common.db import _query_matches_fact_subjects_keywords

    tokens = _match_name_tokens(query)
    if not tokens:
        return False
    return _query_matches_fact_subjects_keywords(tokens, hit.fact_card)


def _person_doc_rank_key(
    hit: SearchHit,
    query: str,
    *,
    have_subject_resume: bool = False,
) -> tuple:
    """Lower is better: subject-named resumes beat docs that only mention them."""
    subject = _subject_tokens(query)
    media_q = bool(_media_content_types_for_query(query))
    person_q = len(subject) >= 2 and not media_q
    ct = (hit.content_type or "").lower()
    resume = _looks_like_resume_file(hit)
    subj_resume = person_q and _subject_named_resume(hit, query)
    foreign_resume = person_q and _foreign_resume_for_subject(
        hit, query, have_subject_resume=have_subject_resume or subj_resume
    )
    is_doc = ct == "document" or resume
    is_text = ct == "text"
    is_media = ct in {"audio", "video", "image"}
    fact_hit = _fact_card_subject_hit(hit, query)
    mentions = fact_hit or _mentions_query_subject(hit, query)
    strong_name = _is_strong_filename_hit(hit, query) if media_q else False
    return (
        0 if subj_resume else 1,
        0 if (person_q and fact_hit and is_doc and not foreign_resume) else 1,
        0 if (person_q and fact_hit and not foreign_resume) else 1,
        0 if strong_name else 1,
        0 if (person_q and is_doc and mentions and not foreign_resume) else 1,
        0 if (person_q and mentions and not foreign_resume) else 1,
        1 if foreign_resume else 0,
        1 if (person_q and is_media) else 0,
        1 if (person_q and is_text and not resume) else 0,
        -(_filename_query_boost(query, hit.filename or "") if media_q else 0.0),
        _recency_lower_better(hit),
    )


def _sort_filesystem_hits(hits: list[SearchHit], query: str) -> None:
    have_subj_resume = any(_subject_named_resume(h, query) for h in hits)
    hits.sort(
        key=lambda h: (
            *_person_doc_rank_key(h, query, have_subject_resume=have_subj_resume),
            h.fts_score if h.fts_score is not None else 999.0,
        )
    )


def _ask_simple_rank_key(hit: SearchHit, query: str) -> tuple:
    """Simple Ask ordering: entity coverage, then FTS/RAG, then recency.

    Replaces the LLM pairwise bubble ranker, which was promoting Facebook/HTML
    noise over org-named invoices and resumes.
    """
    cls = _ask_doc_class(hit)
    noise = 1 if cls == "noise" else 0
    cov = _query_entity_coverage(hit, query)
    fts = hit.fts_score if hit.fts_score is not None else 999.0
    rag = -(hit.rag_score or 0.0)
    return (
        noise,
        -cov,
        0 if cls in {"resume", "cover_letter", "document", "invoice"} else 1,
        fts,
        rag,
        _recency_lower_better(hit),
    )


def _sort_both_hits(hits: list[SearchHit], query: str) -> None:
    """Prefer entity coverage / subject docs, then RAG strength, then FTS."""
    have_subj_resume = any(_subject_named_resume(h, query) for h in hits)
    hits.sort(
        key=lambda h: (
            *_ask_simple_rank_key(h, query),
            *_person_doc_rank_key(h, query, have_subject_resume=have_subj_resume),
            -(h.rag_score or 0.0),
            h.fts_score if h.fts_score is not None else 999.0,
        )
    )


def _sort_rag_hits(
    hits: list[SearchHit],
    query: str,
    media_types: frozenset[str] | set[str] | None = None,
) -> None:
    """Prefer requested media types, then filename overlap, then RAG/FTS scores."""
    wanted = media_types or set()
    hits.sort(
        key=lambda h: (
            0 if (not wanted or _hit_matches_content_types(h, wanted)) else 1,
            -_filename_query_boost(query, h.filename or ""),
            -(h.rag_score or 0.0),
            h.fts_score if h.fts_score is not None else 999.0,
        )
    )


def _unique_paths(hits: list[SearchHit], limit: int | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for hit in hits:
        if hit.path in seen:
            continue
        seen.add(hit.path)
        out.append(hit.path)
        if limit is not None and len(out) >= limit:
            break
    return out


def _top_fsi_hits(hits: list[SearchHit], query: str, n: int = 3) -> list[SearchHit]:
    fsi = [h for h in hits if "fsi" in (h.sources or [])]
    _sort_filesystem_hits(fsi, query)
    return fsi[:n]


def _top_rag_hits(hits: list[SearchHit], n: int = 3) -> list[SearchHit]:
    rag = [h for h in hits if "rag" in (h.sources or []) and h.rag_score is not None]
    rag.sort(key=lambda h: -(h.rag_score or 0.0))
    return rag[:n]


def _supplement_score(hit: SearchHit, query: str) -> float:
    sources = set(hit.sources or [])
    dual = 1.0 if sources >= {"fsi", "rag"} else 0.0
    resume_boost = 1.5 if _looks_like_resume_file(hit) else 0.0
    doc_boost = 0.75 if (hit.content_type or "") in {"document", "text"} else 0.0
    # Freshness: newer (more negative _recency_lower_better) scores higher.
    fresh = max(0.0, min(3.0, -_recency_lower_better(hit) / 1_000_000_000.0))
    class_pen = 0.0 if _topic_allows_doc_class(query, _ask_doc_class(hit), hit) else -5.0
    return (
        dual * 2.0
        + float(hit.rag_score or 0.0)
        + _filename_query_boost(query, hit.filename or "")
        + resume_boost
        + doc_boost
        + (0.5 if hit.relevance_score else 0.0)
        + float(hit.relevance_score or 0.0) * 0.25
        + fresh * 0.15
        + class_pen
    )


_MEDIA_TYPE_TERMS: dict[str, frozenset[str]] = {
    "image": frozenset(
        {
            "picture",
            "pictures",
            "photo",
            "photos",
            "image",
            "images",
            "pic",
            "pics",
            "thumbnail",
            "thumbnails",
            "screenshot",
            "screenshots",
            "jpg",
            "jpeg",
            "png",
            "gif",
            "webp",
        }
    ),
    "audio": frozenset(
        {
            "song",
            "songs",
            "music",
            "audio",
            "track",
            "tracks",
            "album",
            "playlist",
            "podcast",
            "mp3",
            "flac",
            "wav",
            "soundtrack",
        }
    ),
    "video": frozenset(
        {
            "video",
            "videos",
            "movie",
            "movies",
            "clip",
            "clips",
            "film",
            "films",
            "mp4",
            "mkv",
            "webm",
        }
    ),
}

_MEDIA_EXT_BY_TYPE: dict[str, frozenset[str]] = {
    "image": frozenset(
        {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".svg"}
    ),
    "audio": frozenset(
        {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".wma", ".opus", ".aiff"}
    ),
    "video": frozenset(
        {".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".wmv", ".mpeg", ".mpg"}
    ),
}


def _media_content_types_for_query(query: str) -> frozenset[str] | None:
    """Infer likely media content_types from a natural-language file query."""
    tokens = {t for t in re.findall(r"[a-z0-9]+", (query or "").lower()) if t}
    if not tokens:
        return None
    found: set[str] = set()
    for ctype, terms in _MEDIA_TYPE_TERMS.items():
        if tokens & terms:
            found.add(ctype)
    return frozenset(found) if found else None


def _media_intent_terms() -> frozenset[str]:
    terms: set[str] = set()
    for group in _MEDIA_TYPE_TERMS.values():
        terms.update(group)
    return frozenset(terms)


def _query_without_media_intent(query: str) -> str:
    """Drop picture/song/video cue words so FTS matches the subject, not the cue."""
    intent = _media_intent_terms()
    kept = [
        tok
        for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9_\-\.]{0,63}", query or "")
        if tok.lower().strip("._-") not in intent
    ]
    cleaned = " ".join(kept).strip()
    return cleaned or (query or "").strip()


def _is_photo_gallery_query(query: str) -> bool:
    types = _media_content_types_for_query(query)
    return bool(types and "image" in types)


def _is_image_hit(hit: SearchHit) -> bool:
    return _hit_matches_content_types(hit, frozenset({"image"}))


def _hit_matches_content_types(hit: SearchHit, types: frozenset[str] | set[str]) -> bool:
    if not types:
        return True
    wanted = {str(t).lower() for t in types}
    ctype = (hit.content_type or "").lower()
    if ctype in wanted:
        return True
    mime = (hit.mime_type or "").lower()
    for t in wanted:
        if mime.startswith(f"{t}/"):
            return True
    name = (hit.filename or Path(hit.path).name).lower()
    for t in wanted:
        if any(name.endswith(ext) for ext in _MEDIA_EXT_BY_TYPE.get(t, ())):
            return True
    return False


def _filter_hits_by_media_types(
    hits: list[SearchHit],
    types: frozenset[str] | set[str] | None,
) -> list[SearchHit]:
    """Keep matching media hits when the query implies a media type."""
    if not types:
        return hits
    matched = [h for h in hits if _hit_matches_content_types(h, types)]
    return matched if matched else hits


def _filesystem_ask_selected(
    pool: list[SearchHit],
    query: str,
    *,
    ranker_selected: list[str] | None = None,
    limit: int = 16,
) -> list[str]:
    """Expand filesystem Ask selection beyond a single ranker pick.

    Prefer strong filename matches (e.g. Atlantic City__*.JPG). For media-style
    questions (pictures / songs / videos), keep matching media so the answer can
    cite a gallery or playlist.
    """
    by_path = {h.path: h for h in pool}
    media_types = _media_content_types_for_query(query)
    strong = [h for h in pool if _is_strong_filename_hit(h, query)]
    if media_types:
        strong_media = [h for h in strong if _hit_matches_content_types(h, media_types)]
        if strong_media:
            strong = strong_media
        else:
            # Filename token overlap on matching media (atlantic + city in name).
            scored_media: list[tuple[float, SearchHit]] = []
            for h in pool:
                if not _hit_matches_content_types(h, media_types):
                    continue
                boost = _filename_query_boost(query, h.filename or "")
                if boost >= 0.5 or _mentions_query_subject(h, query):
                    scored_media.append((boost, h))
            scored_media.sort(key=lambda x: x[0], reverse=True)
            strong = [h for _, h in scored_media]

    chosen: list[SearchHit] = list(strong)
    if not chosen:
        for h in pool:
            if _mentions_query_subject(h, query) or _filename_query_boost(query, h.filename or "") >= 0.5:
                if media_types and not _hit_matches_content_types(h, media_types):
                    continue
                chosen.append(h)
            if len(chosen) >= limit:
                break

    paths = _unique_paths(chosen, limit=None)
    for path in ranker_selected or []:
        if path in paths:
            continue
        hit = by_path.get(path)
        if hit is None:
            continue
        if media_types and not _hit_matches_content_types(hit, media_types):
            continue
        if _is_strong_filename_hit(hit, query) or _mentions_query_subject(hit, query):
            paths.append(path)
    return paths[:limit]


def _location_intent_query(query: str) -> bool:
    from marvinos_common.yaml_doc import intent_kinds

    return "location" in intent_kinds(query or "")


def _is_own_resume_hit(hit: SearchHit, query: str) -> bool:
    """True when this hit is the query subject's own CV (named or identity match)."""
    if not _looks_like_resume_file(hit):
        return False
    return _subject_named_resume(hit, query) or _resume_identity_matches_subject(
        hit, query
    )


def _keep_freshest_own_resumes(
    hits: list[SearchHit],
    query: str,
    *,
    keep: int = 1,
) -> list[SearchHit]:
    """Drop stale own-resume copies so Downtown–Present cannot drown Wipro current.

    Selection may correctly rank resume-wipro.docx first, but packing a dozen older
    CVs still feeds the answer model conflicting ``…–Present`` employment lines.
    """
    own = [h for h in hits if _is_own_resume_hit(h, query)]
    if len(own) <= keep:
        return hits
    keep_paths = {
        h.path for h in sorted(own, key=_recency_lower_better)[: max(1, keep)]
    }
    own_paths = {h.path for h in own}
    return [h for h in hits if h.path not in own_paths or h.path in keep_paths]


def _supplement_career_resume_hits(
    hits: list[SearchHit], query: str, *, limit: int = 16
) -> list[SearchHit]:
    """Pull own/named resumes into the Ask pool for career asks.

    Generic files like ``resume-wipro.docx`` often lose FTS races against phone
    bills or a stale named CV, so packing must actively fetch the freshest own
    resume even when an older own resume is already in the hit list.
    """
    if not _career_topic_query(query):
        return hits
    seen = {h.path for h in hits}
    extra: list[SearchHit] = []
    tokens = _match_name_tokens(query)
    try:
        from marvinos_common.yaml_doc import looks_like_resume_doc

        fts_q = " ".join(list(tokens[:3]) + ["resume"]).strip() or "resume"
        for rec, score in repo.search_fts(fts_q, limit=limit):
            if rec.path in seen:
                continue
            hit = _hit_from_record(rec, sources=["fsi"], fts_score=score)
            if not (
                _looks_like_resume_file(hit)
                or looks_like_resume_doc(hit.filename, hit.path)
            ):
                continue
            if _filename_suggests_other_person(hit, query) and not _is_own_resume_hit(
                hit, query
            ):
                continue
            extra.append(hit)
            seen.add(hit.path)
        # Filename sweep catches generic own CVs FTS ranked behind a stale named CV.
        for rec in repo.search_filename_matches("resume", limit=max(limit, 25)):
            if rec.path in seen:
                continue
            hit = _hit_from_record(rec, sources=["fsi"])
            if not _is_own_resume_hit(hit, query) and not _subject_named_resume(
                hit, query
            ):
                continue
            extra.append(hit)
            seen.add(hit.path)
            if len(extra) >= limit:
                break
    except Exception as exc:
        log.info(f"career resume supplement skipped err={exc}")
        return hits
    if not extra:
        return hits
    return list(hits) + extra


def _inject_freshest_own_resume(
    paths: list[str],
    pool: list[SearchHit],
    by_path: dict[str, SearchHit],
    query: str,
) -> list[str]:
    """For career asks, guarantee the newest own resume is in the packed set."""
    if not _career_topic_query(query):
        return paths
    # Union packed pool + wider by_path so a stale named CV already in `pool`
    # cannot hide a newer generic own resume (resume-wipro.docx) sitting in by_path.
    own_by_path: dict[str, SearchHit] = {}
    for h in list(pool) + list(by_path.values()):
        if _is_own_resume_hit(h, query):
            own_by_path[h.path] = h
    own = list(own_by_path.values())
    if not own:
        return paths
    best = sorted(own, key=_recency_lower_better)[0]
    if best.path in paths:
        # Move freshest resume to the front.
        return [best.path] + [p for p in paths if p != best.path]
    return [best.path] + paths


def _pack_ask_selected_paths(
    paths: list[str],
    by_path: dict[str, SearchHit],
    query: str,
    *,
    limit: int,
    prefer_doc_classes: list[str] | None = None,
) -> list[str]:
    """Cap Ask sources, drop dirty-bag noise for the question, prefer newest."""
    hits = [by_path[p] for p in paths if p in by_path]
    if not hits:
        return paths[:limit]
    filtered = [
        h for h in hits if _topic_allows_doc_class(query, _ask_doc_class(h), h)
    ]
    # Keep at least something if filters emptied the pool (edge queries).
    pool = filtered or hits
    prefer_list = [c.lower() for c in (prefer_doc_classes or []) if c]
    # Career/employer asks default to resumes even when the planner left prefer empty.
    if not prefer_list and _career_topic_query(query):
        prefer_list = ["resume"]
    prefer = set(prefer_list)
    if prefer:
        preferred = [h for h in pool if _ask_doc_class(h) in prefer]
        # Guided career/identity plans: if preferred classes matched the subject,
        # drop competing papers/Facebook dumps from the packed context.
        preferred_hits = [
            h
            for h in preferred
            if _mentions_query_subject(h, query) or _is_own_resume_hit(h, query)
        ]
        # When the question names an org/person, also keep high-coverage docs
        # even if they are outside prefer_doc_classes (Tamman invoices vs resume).
        # Career asks: do not re-open the door to invoices/bills via entity coverage.
        entity_hits = [
            h
            for h in pool
            if _query_entity_coverage(h, query) >= 0.5
            and h.path not in {p.path for p in preferred_hits}
            and not (
                _career_topic_query(query)
                and _ask_doc_class(h) in {"invoice", "tax", "noise"}
            )
        ]
        if preferred_hits and _career_topic_query(query) and (
            prefer & {"resume", "cover_letter"}
        ):
            # Don't dilute career context with READMEs/SOWs that merely name the person.
            pool = preferred_hits
        elif preferred_hits or entity_hits:
            pool = preferred_hits + entity_hits
    pool.sort(
        key=lambda h: (
            _ask_class_priority(h, query),
            # Higher entity coverage first (john+tamman docs before john-only noise).
            -_query_entity_coverage(h, query),
            # Own resumes (named OR identity) share a tier — then newest wins so
            # Documents/resume-wipro.docx (ended Downtown 12/2025) beats a stale
            # John.C.Vincent.resume that still says Present.
            0 if _is_own_resume_hit(h, query) else 1,
            _recency_lower_better(h),
            # Pairwise bubble ranker writes relevance_score (higher = better).
            -(h.relevance_score or 0.0),
        )
    )
    pool = _keep_freshest_own_resumes(pool, query, keep=1)
    paths = _unique_paths(pool, limit=limit)
    return _inject_freshest_own_resume(paths, pool, by_path, query)[:limit]


def _both_mode_selected(
    pool: list[SearchHit],
    query: str,
    *,
    ranker_selected: list[str] | None = None,
    per_channel: int = 2,
    limit: int = 4,
    prefer_doc_classes: list[str] | None = None,
) -> list[str]:
    """
    Gather many subject-matching documents for Ask.
    Prefer strong filename hits and document types; avoid code when person subject exists.
    Media queries (pictures / songs / videos) stay on matching content types.
    """
    from marvinos_common.yaml_doc import looks_like_resume_doc, looks_like_vendor_doc

    pool = _supplement_career_resume_hits(list(pool), query)
    media_types = _media_content_types_for_query(query)
    if media_types:
        media_pool = [h for h in pool if _hit_matches_content_types(h, media_types)]
        if media_pool:
            pool = media_pool
    by_path = {h.path: h for h in pool}
    subject = _subject_tokens(query)
    ranked_pool = list(pool)
    if not media_types and len(subject) >= 2:
        preferred = _prefer_document_hits(pool)
        if preferred:
            ranked_pool = preferred + [h for h in pool if h.path not in {p.path for p in preferred}]
        ranked_pool = _demote_media_for_person_query(ranked_pool, query)
        # Location questions: resumes/CVs first; demote invoices/receipts whose
        # "location" lines are usually the vendor HQ, not the person.
        if _location_intent_query(query):
            resumes = [
                h for h in ranked_pool if looks_like_resume_doc(h.filename, h.path)
            ]
            subj_resumes = [h for h in resumes if _subject_named_resume(h, query)]
            other_resumes = [h for h in resumes if h.path not in {r.path for r in subj_resumes}]
            # Prefer subject-named resumes; keep other resumes only if none exist.
            resume_first = subj_resumes or other_resumes
            non_vendor = [
                h
                for h in ranked_pool
                if not looks_like_vendor_doc(h.filename, h.path)
                and h.path not in {r.path for r in resumes}
            ]
            vendors = [
                h for h in ranked_pool if looks_like_vendor_doc(h.filename, h.path)
            ]
            if resume_first or non_vendor:
                ranked_pool = resume_first + non_vendor + vendors
                if subj_resumes:
                    # Drop third-party resumes from the location pool entirely.
                    ranked_pool = [
                        h
                        for h in ranked_pool
                        if not _foreign_resume_for_subject(
                            h, query, have_subject_resume=True
                        )
                    ]

    # Person/topic: strong = fact-card subjects/keywords (≥90% fuzzy).
    # Media: strong = filename token coverage.
    # When subject-named resumes exist, drop third-party resumes that only mention
    # the subject (internship/employer lines) so their education is not attributed
    # to the query subject.
    have_subj_resume = (
        len(subject) >= 2
        and not media_types
        and any(_subject_named_resume(h, query) for h in ranked_pool)
    )
    if media_types:
        strong = [h for h in ranked_pool if _is_strong_filename_hit(h, query)]
    elif len(subject) >= 2:
        strong = [
            h
            for h in ranked_pool
            if _fact_card_subject_hit(h, query)
            and not _looks_like_code_file(h)
            and (h.content_type or "").lower() not in {"audio", "video", "image"}
            and not _foreign_resume_for_subject(
                h, query, have_subject_resume=have_subj_resume
            )
            and _topic_allows_doc_class(query, _ask_doc_class(h), h)
        ]
    else:
        strong = [h for h in ranked_pool if _is_strong_filename_hit(h, query)]
    chosen: list[SearchHit] = []

    if strong:
        chosen.extend(strong)
        scored: list[tuple[float, SearchHit]] = []
        strong_paths = {h.path for h in strong}
        for h in ranked_pool:
            if h.path in strong_paths:
                continue
            if not _mentions_query_subject(h, query):
                continue
            if _foreign_resume_for_subject(
                h, query, have_subject_resume=have_subj_resume
            ):
                continue
            if not _topic_allows_doc_class(query, _ask_doc_class(h), h):
                continue
            if _looks_like_code_file(h) and any(not _looks_like_code_file(s) for s in strong):
                continue
            if _looks_like_tabular_file(h) and len(subject) >= 2:
                continue
            # Prefer fact-card subject/keyword hits and document bodies; skip
            # filename-only boosts for non-media person queries.
            if len(subject) >= 2 and not media_types:
                body = f"{h.summary or ''} {h.fact_card or ''}"
                ct = (h.content_type or "").lower()
                if _fact_card_subject_hit(h, query):
                    pass
                elif _subject_named_resume(h, query) and _name_tokens_in_text(subject, body):
                    pass
                elif (
                    _looks_like_resume_file(h)
                    and not have_subj_resume
                    and _name_tokens_in_text(subject, body)
                ):
                    pass
                elif ct in {"document", "text"} and _name_tokens_in_text(subject, body):
                    pass
                else:
                    continue
            elif len(subject) >= 2 and media_types:
                boost = _filename_query_boost(query, h.filename or "")
                if boost < 0.5 and not _mentions_query_subject(h, query):
                    continue
            scored.append((_supplement_score(h, query), h))
        scored.sort(key=lambda x: x[0], reverse=True)
        # Take many supplements so line-only context can pack cross-doc facts.
        for _, h in scored[: max(per_channel * 4, limit)]:
            chosen.append(h)
    else:
        # No strong hits: still surface docs whose fact-card/body mentions subject.
        body_hits = [
            h
            for h in ranked_pool
            if _mentions_query_subject(h, query)
            and not (_looks_like_code_file(h) and len(subject) >= 2)
            and (h.content_type or "").lower() not in {"audio", "video", "image"}
            and not _foreign_resume_for_subject(
                h, query, have_subject_resume=have_subj_resume
            )
            and _topic_allows_doc_class(query, _ask_doc_class(h), h)
        ]
        if body_hits:
            body_hits.sort(
                key=lambda h: (
                    0 if _subject_named_resume(h, query) else 1,
                    0 if _looks_like_resume_file(h) else 1,
                    0 if (h.content_type or "") in {"document", "text"} else 1,
                    _recency_lower_better(h),
                    -_supplement_score(h, query),
                )
            )
            chosen.extend(body_hits[: max(per_channel * 4, limit)])
        for h in _top_fsi_hits(ranked_pool, query, max(per_channel * 3, 8)):
            if h.path in {c.path for c in chosen}:
                continue
            if _foreign_resume_for_subject(
                h, query, have_subject_resume=have_subj_resume
            ):
                continue
            if not _topic_allows_doc_class(query, _ask_doc_class(h), h):
                continue
            if _mentions_query_subject(h, query) or _filename_query_boost(query, h.filename or "") > 0:
                if _looks_like_code_file(h) and len(subject) >= 2:
                    continue
                chosen.append(h)
        for h in _top_rag_hits(ranked_pool, max(per_channel * 2, 6)):
            if h.path in {c.path for c in chosen}:
                continue
            if _foreign_resume_for_subject(
                h, query, have_subject_resume=have_subj_resume
            ):
                continue
            if not _topic_allows_doc_class(query, _ask_doc_class(h), h):
                continue
            if _mentions_query_subject(h, query):
                if _looks_like_code_file(h) and len(subject) >= 2:
                    continue
                chosen.append(h)

    paths = _unique_paths(chosen, limit=None)
    for path in ranker_selected or []:
        hit = by_path.get(path)
        if hit is None:
            continue
        if path in paths:
            continue
        if _foreign_resume_for_subject(
            hit, query, have_subject_resume=have_subj_resume
        ):
            continue
        if not _topic_allows_doc_class(query, _ask_doc_class(hit), hit):
            continue
        if _is_strong_filename_hit(hit, query) or _mentions_query_subject(hit, query):
            paths.append(path)
    return _pack_ask_selected_paths(
        paths,
        by_path,
        query,
        limit=limit,
        prefer_doc_classes=prefer_doc_classes,
    )


def _qdrant_search(
    query: str,
    limit: int,
    *,
    restrict_path: str | None = None,
) -> list[SearchHit]:
    if not settings.rag_enabled:
        return []
    try:
        vector = ollama_rag.embed(settings.embedding_model, query, role="rag")
    except Exception as exc:
        log.info(f"embedding failed err={exc}")
        return []
    # Oversample under ACL only for small pages; huge limits already ask for everything.
    _search_max = 10_000_000
    base = max(1, min(int(limit), _search_max))
    if settings.enforce_user_access and base <= 500:
        fetch_limit = min(max(base * 8, base), _search_max)
    else:
        fetch_limit = base
    restrict_ids: list[int] = []
    restrict_directory = False
    if restrict_path:
        restrict_directory = _restrict_is_directory(restrict_path)
        restrict_ids = repo.list_file_ids_under_path(
            restrict_path, directory=restrict_directory
        )
        if not restrict_ids:
            return []
        # Search inside the selected path instead of filtering a global top-N.
        fetch_limit = min(max(fetch_limit, min(limit, 200)), 2000)
    from marvinos_common import fleet_roster, fleet_router

    targets = fleet_router.rank_endpoints(
        "qdrant",
        local_url=settings.qdrant_uri,
        local_api_key=settings.qdrant_api_key,
        collection=settings.qdrant_collection,
    )
    my_nid = fleet_roster.my_node_id()
    resp = None
    for ep in targets:
        hdrs = {"Content-Type": "application/json", **ep.headers}
        col_candidates = [settings.qdrant_collection]
        if not ep.is_local and settings.qdrant_collection == "marvinos_files" and my_nid:
            alt = f"marvinos_{my_nid}"
            if alt not in col_candidates:
                col_candidates.insert(0, alt)
        try:
            with httpx.Client(timeout=30.0, verify=ep.verify_tls) as client:
                r = None
                for col_name in col_candidates:
                    body: dict[str, Any] = {
                        "vector": vector,
                        "limit": fetch_limit,
                        "with_payload": True,
                    }
                    if restrict_ids and len(restrict_ids) <= 8000:
                        body["filter"] = {
                            "must": [{"key": "file_id", "match": {"any": restrict_ids}}]
                        }
                    r = client.post(
                        f"{ep.url}/collections/{col_name}/points/search",
                        headers=hdrs,
                        json=body,
                    )
                    if (
                        restrict_ids
                        and r is not None
                        and r.status_code >= 400
                        and "filter" in body
                    ):
                        body.pop("filter", None)
                        r = client.post(
                            f"{ep.url}/collections/{col_name}/points/search",
                            headers=hdrs,
                            json=body,
                        )
                    if r.status_code == 200:
                        break
                    if r.status_code != 404:
                        break
            if r is not None and r.status_code == 200:
                fleet_router.mark_healthy(ep.url)
                resp = r
                break
            if r is not None and r.status_code == 404:
                # Collection not yet replicated on this provider — try next healthy peer.
                continue
            if r is not None and r.status_code >= 500:
                fleet_router.mark_failed(ep.url)
            else:
                log.info(f"qdrant search failed host={ep.name} status={r.status_code if r else 'none'}")
                resp = r
                break
        except Exception as exc:
            fleet_router.mark_failed(ep.url)
            log.info(f"qdrant search error host={ep.name} err={exc}")
    if resp is None or resp.status_code != 200:
        return []
    try:
        if True:
            hits = []
            seen_paths: set[str] = set()
            seen_hashes: set[str] = set()
            for item in resp.json().get("result", []):
                payload = item.get("payload") or {}
                raw_path = payload.get("path")
                digest = (payload.get("sha256") or "").strip()
                if digest and digest in seen_hashes:
                    continue

                rec = None
                if digest:
                    # Resolve shared Qdrant doc to the canonical readable active copy.
                    scoped = None
                    for cand in repo.list_active_by_sha256(digest):
                        if not _principal_may_read(cand.path):
                            continue
                        if restrict_path and _path_in_restrict_scope(
                            cand.path, restrict_path, directory=restrict_directory
                        ):
                            scoped = cand
                            break
                        if rec is None:
                            rec = cand
                    rec = scoped or rec
                    if rec is None:
                        continue
                    path = rec.path
                else:
                    if not raw_path or not _principal_may_read(raw_path):
                        continue
                    rec = repo.get_by_path(raw_path)
                    if rec is None or getattr(rec, "hidden_duplicate", 0):
                        continue
                    path = raw_path
                if restrict_path and not _path_in_restrict_scope(
                    path, restrict_path, directory=restrict_directory
                ):
                    continue

                if path in seen_paths:
                    continue
                seen_paths.add(path)
                if digest:
                    seen_hashes.add(digest)
                hits.append(
                    SearchHit(
                        id=rec.id if rec else payload.get("file_id"),
                        path=path,
                        filename=(rec.filename if rec else None) or payload.get("filename") or Path(path).name,
                        mime_type=rec.mime_type if rec else None,
                        size=rec.size if rec else None,
                        modified_time=rec.modified_time if rec else None,
                        document_date=getattr(rec, "document_date", None) if rec else None,
                        summary=rec.summary if rec else payload.get("summary"),
                        fact_card=getattr(rec, "fact_card", None) if rec else None,
                        content_type=rec.content_type if rec else None,
                        processing_status=rec.processing_status if rec else None,
                        sha256=rec.sha256 if rec else payload.get("sha256"),
                        hidden_duplicate=False,
                        tags=json.loads(rec.tags) if rec and rec.tags else None,
                        sources=["rag"],
                        rag_score=float(item.get("score") or 0),
                        snippet=payload.get("chunk_text"),
                    )
                )
                if len(hits) >= limit:
                    break
            return hits
    except Exception as exc:
        log.info(f"qdrant unavailable err={exc}")
        return []


_QDRANT_RECOVER_RE = re.compile(
    r"(?:Recovering collection\s+\S+:\s*)?(\d+)\s*/\s*(\d+)\s*\((\d+)%\)",
    re.IGNORECASE,
)


def _qdrant_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if settings.qdrant_api_key:
        headers["api-key"] = settings.qdrant_api_key
    return headers


def _qdrant_unit_active() -> tuple[bool, str | None]:
    """Return (active, started_at) from systemd without requiring journal access."""
    try:
        proc = subprocess.run(
            [
                "systemctl",
                "show",
                "marvinos-qdrant.service",
                "-p",
                "ActiveState",
                "-p",
                "ActiveEnterTimestamp",
                "--value",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
        state = lines[0] if lines else ""
        started = lines[1] if len(lines) > 1 and lines[1] not in {"", "n/a"} else None
        return state == "active", started
    except Exception:
        return False, None


def _qdrant_recover_from_log() -> dict[str, Any] | None:
    """Parse the latest recover progress from the on-disk Qdrant log (if present)."""
    candidates = [
        Path("/var/lib/marvinos/qdrant/qdrant.log"),
        Path(settings.data_dir) / "qdrant" / "qdrant.log",
    ]
    def _readable_file(path: Path) -> bool:
        try:
            return path.is_file()
        except OSError:
            return False

    path = next((p for p in candidates if _readable_file(p)), None)
    if path is None:
        return None
    try:
        # Tail ~12 KiB — enough for recent recover lines without loading the whole file.
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 12288), os.SEEK_SET)
            chunk = fh.read().decode("utf-8", errors="replace")
    except Exception:
        return None
    last: dict[str, Any] | None = None
    for line in chunk.splitlines():
        m = _QDRANT_RECOVER_RE.search(line)
        if not m:
            continue
        cur, total, pct = int(m.group(1)), int(m.group(2)), int(m.group(3))
        last = {
            "current": cur,
            "total": total,
            "percent": pct if total <= 0 else round(100.0 * cur / total, 1),
        }
    return last


def _qdrant_status() -> dict[str, Any]:
    """Live Qdrant readiness for Files UI (ready / recovering / down), with fleet failover."""
    from marvinos_common import fleet_router

    uri = str(settings.qdrant_uri or "").rstrip("/")
    collection = str(settings.qdrant_collection or "marvinos_files")
    out: dict[str, Any] = {
        "uri": uri or None,
        "collection": collection,
        "ok": False,
        "state": "down",
        "detail": "unreachable",
    }
    unit_active, started_at = _qdrant_unit_active()
    if started_at:
        out["started_at"] = started_at
    out["unit_active"] = unit_active

    targets = fleet_router.rank_endpoints(
        "qdrant",
        local_url=uri,
        local_api_key=settings.qdrant_api_key,
        collection=collection,
    )
    if not targets:
        out["detail"] = "qdrant_uri not configured"
        return out

    last_detail = "unreachable"
    from marvinos_common import fleet_roster

    my_nid = fleet_roster.my_node_id()
    for ep in targets:
        hdrs = dict(ep.headers)
        try:
            with httpx.Client(timeout=2.5, verify=ep.verify_tls) as client:
                ready = client.get(f"{ep.url}/readyz", headers=hdrs)
                if ready.status_code != 200:
                    last_detail = f"{ep.name}: readyz HTTP {ready.status_code}"
                    fleet_router.mark_failed(ep.url)
                    continue
                fleet_router.mark_healthy(ep.url)
                out["ok"] = True
                out["state"] = "ready"
                out["detail"] = "ready"
                out["uri"] = ep.url
                out["provider"] = ep.name
                col_names = [collection]
                if not ep.is_local and collection == "marvinos_files" and my_nid:
                    col_names.insert(0, f"marvinos_{my_nid}")
                coll = None
                for cname in col_names:
                    coll = client.get(f"{ep.url}/collections/{cname}", headers=hdrs)
                    if coll.status_code == 200:
                        out["collection"] = cname
                        break
                if coll is not None and coll.status_code == 200:
                    result = (coll.json() or {}).get("result") or {}
                    out["points_count"] = result.get("points_count")
                    out["indexed_vectors_count"] = result.get("indexed_vectors_count")
                    out["status"] = result.get("status")
                    opt = result.get("optimizer_status")
                    if isinstance(opt, dict):
                        out["optimizer_status"] = opt.get("status") or opt
                    else:
                        out["optimizer_status"] = opt
                elif coll is not None and coll.status_code == 404:
                    out["detail"] = f"collection {collection} missing"
                else:
                    out["detail"] = f"collection HTTP {coll.status_code if coll else 'none'}"
                return out
        except Exception as exc:
            last_detail = f"{ep.name}: {str(exc)[:120]}"
            fleet_router.mark_failed(ep.url)
    out["detail"] = last_detail

    # HTTP down but unit running → cold recovery (Qdrant binds after load).
    recover = _qdrant_recover_from_log()
    if unit_active or recover:
        out["state"] = "recovering"
        if recover:
            out["recover"] = recover
            out["detail"] = (
                f"loading vectors {recover['current']}/{recover['total']} "
                f"({recover['percent']}%)"
            )
        else:
            out["detail"] = "loading collection (HTTP offline until ready)"
    return out


@app.get("/health")
def health() -> dict[str, Any]:
    qd = _qdrant_status()
    return {
        "status": "ok",
        "ollama": ollama.healthy(),
        "qdrant": bool(qd.get("ok")),
        "qdrant_state": qd.get("state"),
        "db": str(settings.db_path),
    }


_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, Any] = {"at": 0.0, "payload": None, "refreshing": False}
_STATUS_CACHE_TTL_SEC = 10.0


def _invalidate_status_cache() -> None:
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE["at"] = 0.0
        _STATUS_CACHE["payload"] = None
        _STATUS_CACHE["refreshing"] = False


def _active_endpoint_urls() -> set[str]:
    """Ollama URLs currently configured for any role (excludes unlinked fleet GPUs)."""
    urls: set[str] = set()
    for role in ("text", "rag", "vision"):
        try:
            for u in settings.resolved_ollama_urls(role=role):
                if u:
                    urls.add(str(u).rstrip("/"))
        except Exception:
            pass
    return urls


def _filter_endpoint_avg_rows(rows: list | None, keep: set[str]) -> list[dict]:
    if not keep:
        return list(rows or []) if isinstance(rows, list) else []
    out: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").rstrip("/")
        if url and url in keep:
            out.append(row)
    return out


def _compute_status_payload() -> dict[str, Any]:
    stats = repo.stats(
        vision_pipeline=bool(settings.vision_enabled),
        vision_max_image_bytes=int(settings.vision_max_image_bytes),
    )
    stats["rag_enabled"] = settings.rag_enabled
    stats["vision_enabled"] = settings.vision_enabled
    stats["scan_roots"] = [str(p) for p in settings.resolved_scan_roots()]
    stats["qdrant"] = _qdrant_status()
    # Hide EMA rows for GPUs / peers that are no longer configured.
    active = _active_endpoint_urls()
    if active:
        stats["vision_endpoint_avgs"] = _filter_endpoint_avg_rows(
            stats.get("vision_endpoint_avgs"), active
        )
        stats["rag_endpoint_avgs"] = _filter_endpoint_avg_rows(
            stats.get("rag_endpoint_avgs"), active
        )
    try:
        # Full-universe counts (not capped at the old 2000 UI page size).
        fq = _failed_queue_with_acks(include_acked=False, limit=1)
        stats["failed_queue_unacked"] = int((fq.get("counts") or {}).get("active") or 0)
        stats["failed_queue_acked"] = int((fq.get("counts") or {}).get("acked") or 0)
        stats["failed_queue_truncated"] = bool((fq.get("counts") or {}).get("truncated"))
    except Exception:
        stats["failed_queue_unacked"] = int(stats.get("errors") or 0)
        stats["failed_queue_acked"] = 0
        stats["failed_queue_truncated"] = False
    return stats


def _refresh_status_bg() -> None:
    try:
        payload = _compute_status_payload()
        with _STATUS_CACHE_LOCK:
            _STATUS_CACHE["at"] = time.monotonic()
            _STATUS_CACHE["payload"] = payload
    except Exception:
        pass
    finally:
        with _STATUS_CACHE_LOCK:
            _STATUS_CACHE["refreshing"] = False


def _with_live_indexing_hold(payload: dict[str, Any]) -> dict[str, Any]:
    """Yield leases are short-lived; do not serve them from the 10s status cache."""
    out = dict(payload)
    paused = repo.indexing_paused()
    yielded = repo.indexing_yielded()
    session = gpu_session.public_status()
    out["indexing_paused"] = paused
    out["indexing_yielded"] = yielded
    out["indexing_held"] = repo.indexing_held()
    out["gpu_session"] = session
    out["gpu_session_active"] = bool(session.get("active"))
    return out


@app.get("/status")
def status() -> dict[str, Any]:
    now = time.monotonic()
    with _STATUS_CACHE_LOCK:
        cached = _STATUS_CACHE.get("payload")
        age = now - float(_STATUS_CACHE.get("at") or 0.0)
        if cached is not None:
            if age >= _STATUS_CACHE_TTL_SEC and not _STATUS_CACHE.get("refreshing"):
                _STATUS_CACHE["refreshing"] = True
                threading.Thread(target=_refresh_status_bg, daemon=True).start()
            return _with_live_indexing_hold(cached)

    payload = _compute_status_payload()
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE["at"] = time.monotonic()
        _STATUS_CACHE["payload"] = payload
    return _with_live_indexing_hold(payload)


def _desktop_agent_headers() -> dict[str, str]:
    headers: dict[str, str] = {}
    if _LOCAL_API_TOKEN:
        headers["X-MarvinOS-Token"] = _LOCAL_API_TOKEN
    return headers


@app.get("/system/dictation")
def system_dictation() -> dict[str, Any]:
    """Whether MarvinOS Voice is dictating for the signed-in desktop user."""
    principal = get_current_principal()
    if principal is None:
        return {"active": False}
    home = home_dir_for_username(principal.username)
    return {
        "active": bool(
            dictation_active(home=home or None, uid=principal.uid)
        )
    }


@app.get("/system/load")
def system_load() -> dict[str, Any]:
    """Host CPU / RAM / GPU load via desktop agent (1s UI poll).

    Enriches the payload with host power: measured GPU (all nvidia-smi GPUs)
    + RAPL CPU, and class-based RAM/storage estimates.
    """
    from marvinos_common.host_power import merge_power_into_load

    data: dict[str, Any]
    try:
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(
                f"{settings.desktop_agent_url.rstrip('/')}/load",
                headers=_desktop_agent_headers(),
            )
            if resp.status_code == 200:
                data = resp.json()
                data["source"] = "desktop_agent"
            else:
                data = {
                    "source": "desktop_agent",
                    "error": f"agent HTTP {resp.status_code}",
                    "cpu_percent": None,
                    "ram_used_gib": None,
                    "ram_total_gib": None,
                    "gpu": {"available": False},
                }
    except Exception as exc:
        data = {
            "source": "desktop_agent",
            "error": str(exc)[:200],
            "cpu_percent": None,
            "ram_used_gib": None,
            "ram_total_gib": None,
            "gpu": {"available": False},
        }
    try:
        return merge_power_into_load(data)
    except Exception:
        data.setdefault("power", {"watts": None, "estimated": None})
        return data


def _ops_endpoint_catalog() -> list[dict[str, Any]]:
    """Configured Ollama endpoints with role flags for ops insights."""
    roles = settings.ollama_endpoint_roles()
    urls: list[str] = []
    seen: set[str] = set()
    for role in ("text", "rag", "vision"):
        for url in settings.resolved_ollama_urls(role=role):
            key = str(url).rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)
            urls.append(str(url).rstrip("/"))
    out: list[dict[str, Any]] = []
    for url in urls:
        flags = roles.get(url.lower()) or {}
        out.append(
            {
                "url": url,
                "text": bool(flags.get("text", url == settings.resolved_ollama_urls()[0])),
                "rag": bool(flags.get("rag", False)),
                "vision": bool(flags.get("vision", False)),
            }
        )
    return out


def _probe_endpoint(url: str, *, timeout: float = 2.5) -> dict[str, Any]:
    import httpx
    from marvinos_common.ollama_client import is_loopback_url

    started = time.monotonic()
    try:
        with httpx.Client(timeout=timeout, verify=is_loopback_url(url)) as client:
            resp = client.get(f"{url.rstrip('/')}/api/tags")
            elapsed_ms = int((time.monotonic() - started) * 1000)
            if resp.status_code != 200:
                return {"ok": False, "status_code": resp.status_code, "latency_ms": elapsed_ms}
            models = [
                str(m.get("name") or "")
                for m in (resp.json() or {}).get("models") or []
                if isinstance(m, dict)
            ]
            return {
                "ok": True,
                "status_code": 200,
                "latency_ms": elapsed_ms,
                "model_count": len(models),
                "has_vision_model": any(
                    "vl" in n.lower() or "vision" in n.lower() for n in models
                ),
            }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc)[:180],
            "latency_ms": int((time.monotonic() - started) * 1000),
        }


@app.get("/system/ops-insights")
def ops_insights() -> dict[str, Any]:
    """Queue + endpoint + GPU snapshot for the Files Ops Insights dialog."""
    stats = repo.stats(
        vision_pipeline=bool(settings.vision_enabled),
        vision_max_image_bytes=int(settings.vision_max_image_bytes),
    )
    jobs_by_type: list[dict[str, Any]] = []
    try:
        with repo.connect() as conn:
            rows = conn.execute(
                """
                SELECT job_type, status, COUNT(*) AS c
                FROM jobs
                WHERE status IN ('pending', 'processing', 'error')
                GROUP BY job_type, status
                ORDER BY c DESC
                LIMIT 40
                """
            ).fetchall()
            jobs_by_type = [
                {
                    "job_type": r["job_type"],
                    "status": r["status"],
                    "count": int(r["c"]),
                }
                for r in rows
            ]
    except Exception as exc:
        log.info("ops_insights jobs query failed err=%s", exc)

    activity = worker_activity()
    busy_by_url: dict[str, list[str]] = {}
    for ep in activity.get("endpoints") or []:
        url = str((ep or {}).get("url") or "").rstrip("/")
        roles_busy = sorted(
            {
                str(j.get("role") or "")
                for j in (ep.get("jobs") or [])
                if j.get("role")
            }
        )
        busy_by_url[url] = roles_busy

    endpoints = []
    for item in _ops_endpoint_catalog():
        url = item["url"]
        probe = _probe_endpoint(url)
        busy_roles = busy_by_url.get(url) or busy_by_url.get(url.lower()) or []
        endpoints.append(
            {
                **item,
                "busy_roles": busy_roles,
                "idle": not busy_roles,
                "reachable": bool(probe.get("ok")),
                "probe": probe,
            }
        )

    load = system_load()
    gpus = load.get("gpus") if isinstance(load.get("gpus"), list) else []
    if not gpus and isinstance(load.get("gpu"), dict) and load["gpu"].get("available"):
        gpus = [load["gpu"]]

    vision_waiting = int(stats.get("vision_waiting") or 0)
    rag_waiting = int(stats.get("rag_waiting") or 0)
    pending_jobs = int(stats.get("pending_jobs") or 0)
    vision_endpoints = [e for e in endpoints if e.get("vision")]
    rag_endpoints = [e for e in endpoints if e.get("rag")]
    idle_vision = [e for e in vision_endpoints if e.get("idle") and e.get("reachable")]
    down_vision = [e for e in vision_endpoints if not e.get("reachable")]
    idle_rag = [e for e in rag_endpoints if e.get("idle") and e.get("reachable")]

    hints: list[str] = []
    if vision_waiting >= 50 and idle_vision:
        names = ", ".join(e["url"] for e in idle_vision[:4])
        hints.append(
            f"Vision queue is {vision_waiting:,} but {len(idle_vision)} vision "
            f"endpoint(s) are idle/reachable ({names}). Local GPUs may be stuck "
            f"waiting on a lock or hung Ollama call."
        )
    if vision_waiting >= 50 and down_vision:
        names = ", ".join(e["url"] for e in down_vision[:4])
        hints.append(
            f"{len(down_vision)} vision endpoint(s) unreachable while queue is "
            f"{vision_waiting:,}: {names}."
        )
    if rag_waiting >= 100 and idle_rag:
        hints.append(
            f"RAG waiting {rag_waiting:,} with {len(idle_rag)} idle RAG endpoint(s)."
        )
    delete_pending = sum(
        int(j["count"])
        for j in jobs_by_type
        if j.get("job_type") == "rag_delete" and j.get("status") == "pending"
    )
    if delete_pending >= 1000:
        hints.append(
            f"{delete_pending:,} pending rag_delete jobs — cleanup backlog can "
            f"crowd out new embeds even when a GPU looks busy."
        )
    low_util = [
        g
        for g in gpus
        if float(g.get("util_percent") or 0) < 15
        and float(g.get("mem_used_mib") or 0) > 200
    ]
    if low_util and (vision_waiting >= 50 or rag_waiting >= 100):
        bits = ", ".join(
            f"{g.get('name') or 'GPU'}@{g.get('util_percent')}%" for g in low_util[:3]
        )
        hints.append(
            f"GPU(s) mostly idle despite large queues: {bits}. Work may be pinned "
            f"to a remote endpoint or blocked before it reaches the GPU."
        )
    if not hints:
        hints.append("No obvious idle-GPU / queue mismatch from this snapshot.")

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "queues": {
            "vision_waiting": vision_waiting,
            "rag_waiting": rag_waiting,
            "pending_jobs": pending_jobs,
            "processing_jobs": int(stats.get("processing_jobs") or 0),
            "errors": int(stats.get("errors") or 0),
            "files_by_status": stats.get("by_status") or {},
            "rag_by_status": stats.get("by_rag_status") or {},
            "jobs_by_type": jobs_by_type,
        },
        "endpoints": endpoints,
        "gpus": gpus,
        "load": {
            "cpu_percent": load.get("cpu_percent"),
            "ram_used_gib": load.get("ram_used_gib"),
            "ram_total_gib": load.get("ram_total_gib"),
        },
        "worker_activity": activity,
        "hints": hints,
        "log_files": sorted(
            p.name
            for p in Path(settings.logs_dir).glob("*.log")
            if p.is_file()
        )[:24],
    }


@app.get("/system/logs")
def system_logs(
    name: str = Query("vision_indexer", min_length=1, max_length=64),
    lines: int = Query(200, ge=5, le=2000),
) -> dict[str, Any]:
    """Tail a MarvinOS service log from the indexer logs directory."""
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "", name).removesuffix(".log")
    if not safe:
        raise HTTPException(status_code=400, detail="invalid log name")
    path = Path(settings.logs_dir) / f"{safe}.log"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"log not found: {safe}.log")
    try:
        # Read only the tail window so multi-GB logs don't blow RAM/CPU.
        max_bytes = max(65536, int(lines) * 1024)
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            data = fh.read()
        text = data.decode("utf-8", errors="replace")
        body = "\n".join(text.splitlines()[-int(lines) :])
    except OSError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {
        "name": f"{safe}.log",
        "path": str(path),
        "lines": lines,
        "chars": len(body),
        "content": body,
    }


_LOG_LEVEL_JSON_RE = re.compile(
    r'"level"\s*:\s*"(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)"',
    re.IGNORECASE,
)
_LOG_LEVEL_PLAIN_RE = re.compile(
    r"(?:^|[\s\|])(CRITICAL|ERROR|WARNING|WARN)(?:[\s\|:]|$)",
    re.IGNORECASE,
)


def _classify_log_line(line: str) -> str | None:
    """Return 'error', 'warning', or None for a single log line."""
    text = (line or "").strip()
    if not text:
        return None
    m = _LOG_LEVEL_JSON_RE.search(text)
    if m:
        level = m.group(1).upper()
        if level in {"ERROR", "CRITICAL"}:
            return "error"
        if level in {"WARNING", "WARN"}:
            return "warning"
        return None
    m = _LOG_LEVEL_PLAIN_RE.search(text)
    if not m:
        return None
    level = m.group(1).upper()
    if level in {"ERROR", "CRITICAL"}:
        return "error"
    return "warning"


def _tail_log_text(path: Path, *, lines: int = 400) -> str:
    max_bytes = max(65536, int(lines) * 1024)
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            data = fh.read()
        text = data.decode("utf-8", errors="replace")
        return "\n".join(text.splitlines()[-int(lines) :])
    except OSError:
        return ""


def _ops_log_ack_path() -> Path:
    return Path(settings.config_dir) / "ops_log_health_ack.json"


def _load_ops_log_ack() -> dict[str, Any]:
    path = _ops_log_ack_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _save_ops_log_ack(payload: dict[str, Any]) -> None:
    path = _ops_log_ack_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _ops_log_baselines(ack: dict[str, Any]) -> dict[str, int]:
    raw = ack.get("baselines") if isinstance(ack, dict) else None
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for name, meta in raw.items():
        key = str(name or "").strip()
        if not key:
            continue
        if isinstance(meta, dict):
            try:
                out[key] = max(0, int(meta.get("size") or 0))
            except (TypeError, ValueError):
                continue
        else:
            try:
                out[key] = max(0, int(meta))
            except (TypeError, ValueError):
                continue
    return out


def _read_log_since(
    path: Path,
    *,
    since_size: int = 0,
    lines: int = 400,
) -> str:
    """Read log text newer than ``since_size`` (byte offset), capped to a tail window."""
    max_bytes = max(65536, int(lines) * 1024)
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    # Rotated / truncated: treat the whole current file as new.
    start = 0 if size < since_size else max(0, int(since_size))
    if size <= start:
        return ""
    unread = size - start
    if unread > max_bytes:
        start = size - max_bytes
    try:
        with path.open("rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-int(lines) :])


def _scan_ops_log_health(
    *,
    lines_per_log: int = 400,
    max_samples: int = 60,
) -> dict[str, Any]:
    """Scan service logs for WARNING/ERROR, honoring the clear/ack byte baselines."""
    logs_dir = Path(settings.logs_dir)
    files = sorted(p for p in logs_dir.glob("*.log") if p.is_file())[:32]
    ack = _load_ops_log_ack()
    baselines = _ops_log_baselines(ack)
    cleared_at = str(ack.get("cleared_at") or "").strip() or None
    by_file: list[dict[str, Any]] = []
    samples: list[dict[str, str]] = []
    error_count = 0
    warning_count = 0
    for path in files:
        since = baselines.get(path.name, 0)
        body = _read_log_since(path, since_size=since, lines=lines_per_log)
        file_errors = 0
        file_warnings = 0
        for raw in body.splitlines():
            kind = _classify_log_line(raw)
            if kind == "error":
                file_errors += 1
                error_count += 1
            elif kind == "warning":
                file_warnings += 1
                warning_count += 1
            else:
                continue
            if len(samples) < max_samples:
                samples.append(
                    {
                        "level": kind,
                        "log": path.name,
                        "line": raw.strip()[:500],
                    }
                )
        if file_errors or file_warnings:
            by_file.append(
                {
                    "name": path.name,
                    "errors": file_errors,
                    "warnings": file_warnings,
                }
            )
    if error_count:
        assessment = "error"
    elif warning_count:
        assessment = "warning"
    else:
        assessment = "ok"
    if error_count or warning_count:
        summary = (
            f"{error_count} new error(s), {warning_count} new warning(s) "
            f"across {len(by_file)} log file(s)"
        )
        if cleared_at:
            summary += f" since clear at {cleared_at}"
    elif cleared_at:
        summary = (
            f"No new warnings or errors since clear at {cleared_at} "
            f"({len(files)} log file(s) scanned)"
        )
    else:
        summary = (
            f"No warnings or errors in the last {lines_per_log} lines "
            f"of {len(files)} log file(s)"
        )
    return {
        "assessment": assessment,
        "scanned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "logs_dir": str(logs_dir),
        "files_scanned": len(files),
        "lines_per_log": lines_per_log,
        "error_count": error_count,
        "warning_count": warning_count,
        "by_file": by_file,
        "samples": samples,
        "summary": summary,
        "cleared_at": cleared_at,
    }


def _snapshot_ops_log_baselines() -> dict[str, dict[str, int]]:
    logs_dir = Path(settings.logs_dir)
    baselines: dict[str, dict[str, int]] = {}
    for path in sorted(p for p in logs_dir.glob("*.log") if p.is_file())[:32]:
        try:
            size = int(path.stat().st_size)
        except OSError:
            continue
        baselines[path.name] = {"size": size}
    return baselines


@app.get("/system/ops-log-health")
def ops_log_health(
    lines_per_log: int = Query(400, ge=50, le=2000),
    max_samples: int = Query(60, ge=5, le=200),
) -> dict[str, Any]:
    """Scan service log tails for WARNING/ERROR and return a traffic-light summary."""
    return _scan_ops_log_health(
        lines_per_log=lines_per_log,
        max_samples=max_samples,
    )


@app.post("/system/ops-log-health/clear")
def ops_log_health_clear() -> dict[str, Any]:
    """Acknowledge current log tails so only newer WARNING/ERROR lines re-arm the button."""
    cleared_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    payload = {
        "cleared_at": cleared_at,
        "baselines": _snapshot_ops_log_baselines(),
        "updated_at": cleared_at,
    }
    try:
        _save_ops_log_ack(payload)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    health = _scan_ops_log_health()
    health["cleared"] = True
    health["cleared_at"] = cleared_at
    health["summary"] = (
        f"Cleared ops log health at {cleared_at}. "
        "Only new warnings/errors after this point will re-arm the button."
    )
    health["assessment"] = "ok"
    health["error_count"] = 0
    health["warning_count"] = 0
    health["by_file"] = []
    health["samples"] = []
    return health


# Attributes whose raw count means the disk is in trouble. Seagate packs some of
# these (command timeout is "8 8 8"); the leading integer is the count that matters.
# Runtime bad blocks stay a warning while the drive's own SMART assessment still
# passes and the attribute has not crossed its threshold. A non-zero count is
# worth watching, and it can be silenced until the counter rises.
_SMART_PROBLEM_ATTRS = {
    5: ("reallocated sectors", "failing"),
    10: ("spin retries", "warning"),
    183: ("runtime bad blocks", "warning"),
    184: ("end-to-end errors", "failing"),
    187: ("reported uncorrectable", "failing"),
    188: ("command timeouts", "warning"),
    197: ("pending sectors", "failing"),
    198: ("offline uncorrectable", "failing"),
    199: ("UDMA CRC errors", "warning"),
}
_SMART_INFO_ATTRS = {9: "power-on hours", 194: "temperature"}
_SKIP_DISK_PREFIXES = ("loop", "ram", "zram", "dm-", "sr", "fd")
# Devices that wedged a smartctl in uninterruptible sleep. Probing them again
# would pile blocked threads onto the file API.
_stuck_smart_devices: set[str] = set()
_drive_health_lock = threading.Lock()
_drive_health_cache: dict[str, Any] | None = None
_drive_health_cache_at = 0.0
_DRIVE_HEALTH_CACHE_TTL_SEC = 90.0


def _drive_silence_path() -> Path:
    return Path(settings.config_dir) / "drive_health_silences.json"


def _load_drive_silences() -> list[dict[str, Any]]:
    path = _drive_silence_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return []
    items = raw.get("silences") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict) and item.get("problem_id"):
            out.append(item)
    return out


def _save_drive_silences(items: list[dict[str, Any]]) -> None:
    path = _drive_silence_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    payload = {"silences": items, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _drive_match_key(serial: str | None, name: str | None, model: str | None) -> str:
    serial_s = str(serial or "").strip()
    if serial_s:
        return f"serial:{serial_s}"
    return f"name:{(name or '').strip()}|model:{(model or '').strip()}"


def _find_silence(
    silences: list[dict[str, Any]],
    *,
    serial: str | None,
    name: str | None,
    model: str | None,
    problem_id: str,
) -> dict[str, Any] | None:
    want = _drive_match_key(serial, name, model)
    for item in silences:
        if str(item.get("problem_id") or "") != problem_id:
            continue
        have = _drive_match_key(item.get("serial"), item.get("name"), item.get("model"))
        if have == want:
            return item
    return None


def _invalidate_drive_health_cache() -> None:
    global _drive_health_cache, _drive_health_cache_at
    _drive_health_cache = None
    _drive_health_cache_at = 0.0


def _raw_count(row: dict) -> int | None:
    raw = row.get("raw") or {}
    text = str(raw.get("string") or "").strip()
    match = re.match(r"(-?\d+)", text)
    if match:
        return int(match.group(1))
    value = raw.get("value")
    if isinstance(value, int):
        return value
    return None


def _attr_rows(data: dict) -> list[dict[str, Any]]:
    rows = []
    for row in (data.get("ata_smart_attributes") or {}).get("table") or []:
        attr_id = int(row.get("id") or 0)
        if attr_id not in _SMART_PROBLEM_ATTRS and attr_id not in _SMART_INFO_ATTRS:
            continue
        label = _SMART_PROBLEM_ATTRS.get(attr_id, (None, None))[0] or _SMART_INFO_ATTRS.get(attr_id)
        count = _raw_count(row)
        rows.append(
            {
                "id": attr_id,
                "name": str(row.get("name") or label),
                "label": label,
                "raw": str((row.get("raw") or {}).get("string") or count or "0"),
                "count": count,
                "value": row.get("value"),
                "worst": row.get("worst"),
                "thresh": row.get("thresh"),
                "when_failed": str(row.get("when_failed") or ""),
            }
        )
    return rows


def _recent_ata_errors(data: dict) -> tuple[int | None, list[str]]:
    log = data.get("ata_smart_error_log") or {}
    summary = log.get("summary") or {}
    count = summary.get("count")
    lines: list[str] = []
    for row in (log.get("table") or [])[:5]:
        if not isinstance(row, dict):
            continue
        hours = row.get("lifetime_hours")
        desc = row.get("error_description") or row.get("description") or ""
        number = row.get("error_number")
        bits = []
        if number is not None:
            bits.append(f"#{number}")
        if hours is not None:
            bits.append(f"{hours} h")
        if desc:
            bits.append(str(desc))
        if bits:
            lines.append(" · ".join(bits))
    return (int(count) if isinstance(count, int) else None), lines


def _last_self_test(data: dict) -> str | None:
    table = (
        ((data.get("ata_smart_self_test_log") or {}).get("standard") or {}).get("table")
        or []
    )
    if not table or not isinstance(table[0], dict):
        return None
    last = table[0]
    kind = ((last.get("type") or {}).get("string")) or "self-test"
    status = (last.get("status") or {})
    text = status.get("string") or "unknown"
    hours = last.get("lifetime_hours")
    when = f" at {hours} h" if hours is not None else ""
    return f"{kind} — {text}{when}"


def summarize_smart(data: dict | None, err: str | None) -> dict[str, Any]:
    """Turn one smartctl JSON document into the fields the Files UI renders."""
    if not data or not (
        data.get("smart_status")
        or data.get("ata_smart_attributes")
        or data.get("nvme_smart_health_information_log")
    ):
        message = err or "no SMART data"
        return {
            "assessment": "unavailable",
            "summary": message,
            "problems": [
                {
                    "severity": "failing",
                    "text": message,
                    "problem_id": "smart:unavailable",
                    "count": None,
                    "silenceable": False,
                }
            ],
            "attributes": [],
            "error_count": None,
            "recent_errors": [],
            "self_test": None,
            "temperature_c": None,
            "power_on_hours": None,
            "model": None,
            "serial": None,
        }

    problems: list[dict[str, str]] = []
    attributes = []
    for row in _attr_rows(data):
        shown = row["raw"]
        if row["id"] == 194 and row["count"] is not None:
            shown = f"{row['count']}°C"
        attributes.append(
            {
                "id": row["id"],
                "name": row["name"],
                "label": row["label"],
                "raw": shown,
                "value": row["value"],
                "worst": row["worst"],
                "thresh": row["thresh"],
                "when_failed": row["when_failed"],
            }
        )
        kind = _SMART_PROBLEM_ATTRS.get(row["id"])
        if kind is None:
            continue
        label, severity = kind
        failed = row["when_failed"].strip()
        count = row["count"] or 0
        problem_id = f"attr:{row['id']}"
        if failed:
            problems.append(
                {
                    "severity": "failing",
                    "text": f"{label}: {row['raw']} ({failed})",
                    "problem_id": problem_id,
                    "attr_id": row["id"],
                    "count": count,
                    "silenceable": False,
                }
            )
        elif count > 0:
            problems.append(
                {
                    "severity": severity,
                    "text": f"{label}: {row['raw']}",
                    "problem_id": problem_id,
                    "attr_id": row["id"],
                    "count": count,
                    "silenceable": severity == "warning",
                }
            )

    nvme = data.get("nvme_smart_health_information_log") or {}
    if nvme:
        media = int(nvme.get("media_errors") or 0)
        err_entries = int(nvme.get("num_err_log_entries") or 0)
        warning = int(nvme.get("critical_warning") or 0)
        spare = nvme.get("available_spare")
        spare_limit = nvme.get("available_spare_threshold")
        used = nvme.get("percentage_used")
        if warning:
            problems.append(
                {
                    "severity": "failing",
                    "text": f"NVMe critical warning 0x{warning:02x}",
                    "problem_id": "nvme:critical_warning",
                    "count": warning,
                    "silenceable": False,
                }
            )
        if media:
            problems.append(
                {
                    "severity": "failing",
                    "text": f"NVMe media errors: {media}",
                    "problem_id": "nvme:media_errors",
                    "count": media,
                    "silenceable": False,
                }
            )
        if err_entries:
            problems.append(
                {
                    "severity": "warning",
                    "text": f"NVMe error log entries: {err_entries}",
                    "problem_id": "nvme:num_err_log_entries",
                    "count": err_entries,
                    "silenceable": True,
                }
            )
        if (
            isinstance(spare, int)
            and isinstance(spare_limit, int)
            and spare <= spare_limit
        ):
            problems.append(
                {
                    "severity": "failing",
                    "text": f"NVMe spare {spare}% at or below threshold {spare_limit}%",
                    "problem_id": "nvme:available_spare",
                    "count": spare,
                    "silenceable": False,
                }
            )
        if isinstance(used, int) and used >= 90:
            problems.append(
                {
                    "severity": "warning",
                    "text": f"NVMe life used: {used}%",
                    "problem_id": "nvme:percentage_used",
                    "count": used,
                    "silenceable": True,
                }
            )
        for label, key in (
            ("media errors", "media_errors"),
            ("error log entries", "num_err_log_entries"),
            ("spare", "available_spare"),
            ("life used", "percentage_used"),
            ("power-on hours", "power_on_hours"),
        ):
            if nvme.get(key) is not None:
                raw = nvme.get(key)
                if key == "available_spare":
                    raw = f"{raw}%"
                elif key == "percentage_used":
                    raw = f"{raw}%"
                attributes.append({"id": None, "name": key, "label": label, "raw": str(raw)})

    error_count, recent_errors = _recent_ata_errors(data)
    if error_count:
        problems.append(
            {
                "severity": "warning",
                "text": f"SMART error log: {error_count} entr{'y' if error_count == 1 else 'ies'}",
                "problem_id": "ata:error_log",
                "count": int(error_count),
                "silenceable": True,
            }
        )
    self_test = _last_self_test(data)
    if self_test and "without error" not in self_test.lower() and "passed" not in self_test.lower():
        problems.append(
            {
                "severity": "warning",
                "text": f"last self-test: {self_test}",
                "problem_id": "ata:self_test",
                "count": None,
                "silenceable": False,
            }
        )

    temp = (data.get("temperature") or {}).get("current")
    if temp is None and nvme.get("temperature") is not None:
        temp = int(nvme["temperature"])
        if temp > 200:
            temp -= 273
    hours = (data.get("power_on_time") or {}).get("hours")
    if hours is None and nvme.get("power_on_hours") is not None:
        hours = nvme.get("power_on_hours")

    passed = (data.get("smart_status") or {}).get("passed")
    if passed is False:
        problems.insert(0, {"severity": "failing", "text": "SMART overall assessment FAILED"})

    if any(p["severity"] == "failing" for p in problems) or passed is False:
        assessment = "failing"
    elif problems:
        assessment = "warning"
    else:
        assessment = "passed"

    bits = [assessment.upper()]
    if isinstance(temp, int):
        bits.append(f"{temp}°C")
    if isinstance(hours, int):
        bits.append(f"{hours:,} h")
    if problems:
        bits.append(problems[0]["text"])

    return {
        "assessment": assessment,
        "summary": " · ".join(bits),
        "problems": problems,
        "attributes": attributes,
        "error_count": error_count,
        "recent_errors": recent_errors,
        "self_test": self_test,
        "temperature_c": int(temp) if isinstance(temp, int) else None,
        "power_on_hours": int(hours) if isinstance(hours, int) else None,
        "model": data.get("model_name") or data.get("model_family"),
        "serial": data.get("serial_number"),
    }


def _apply_drive_silences(
    drive: dict[str, Any],
    silences: list[dict[str, Any]],
) -> dict[str, Any]:
    """Mark silenced / re-triggered warnings and recompute assessment for the UI."""
    original = str(drive.get("assessment") or "unavailable")
    serial = drive.get("serial")
    name = drive.get("name")
    model = drive.get("model")
    active: list[dict[str, Any]] = []
    for problem in drive.get("problems") or []:
        if not isinstance(problem, dict):
            continue
        item = dict(problem)
        problem_id = str(item.get("problem_id") or "")
        count = item.get("count")
        try:
            count_i = int(count) if count is not None else None
        except (TypeError, ValueError):
            count_i = None
        silence = (
            _find_silence(
                silences, serial=serial, name=name, model=model, problem_id=problem_id
            )
            if problem_id
            else None
        )
        item["silenced"] = False
        item["retriggered"] = False
        if (
            silence
            and item.get("silenceable")
            and item.get("severity") == "warning"
            and count_i is not None
        ):
            try:
                silenced_at = int(silence.get("silenced_count"))
            except (TypeError, ValueError):
                silenced_at = None
            if silenced_at is not None and count_i <= silenced_at:
                item["silenced"] = True
                item["silenced_count"] = silenced_at
                item["text"] = f"{item.get('text')} (silenced at count {silenced_at})"
            elif silenced_at is not None and count_i > silenced_at:
                item["retriggered"] = True
                item["silenced_count"] = silenced_at
                item["text"] = (
                    f"{item.get('text')} — warning re-triggered: count rose "
                    f"from silenced baseline {silenced_at} to {count_i}"
                )
        active.append(item)

    drive["problems"] = active
    visible = [p for p in active if not p.get("silenced")]
    if original == "unavailable":
        assessment = "unavailable"
    elif any(p.get("severity") == "failing" for p in visible):
        assessment = "failing"
    elif any(p.get("severity") == "warning" for p in visible):
        assessment = "warning"
    else:
        assessment = "passed"

    bits = [assessment.upper()]
    if drive.get("temperature_c") is not None:
        bits.append(f"{drive['temperature_c']}°C")
    if drive.get("power_on_hours") is not None:
        bits.append(f"{int(drive['power_on_hours']):,} h")
    if visible:
        bits.append(str(visible[0].get("text") or ""))
    elif any(p.get("silenced") for p in active):
        bits.append("silenced warning(s)")
    drive["assessment"] = assessment
    drive["summary"] = " · ".join(bits)
    drive["active_warning_count"] = sum(
        1 for p in visible if p.get("severity") == "warning"
    )
    drive["silenced_warning_count"] = sum(1 for p in active if p.get("silenced"))
    return drive


def _smartctl_json(device: str, extra: list[str], seconds: float = 8.0) -> tuple[dict | None, str | None]:
    """Run smartctl. A wedged drive is reported as a timeout instead of blocking the API."""
    if device in _stuck_smart_devices:
        return None, "drive stopped responding earlier; skipped until reboot"
    try:
        proc = subprocess.Popen(
            ["smartctl", "-j", "-a", *extra, device],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError:
        raise
    except OSError as exc:
        return None, str(exc)
    try:
        out, err = proc.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            _stuck_smart_devices.add(device)
        return None, "timed out waiting for the drive"
    text = (out or "").strip()
    data = None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
    if data is None:
        detail = (err or "").strip() or text[:300] or f"smartctl exit {proc.returncode}"
        return None, detail
    messages = ((data.get("smartctl") or {}).get("messages") or [])
    message = "; ".join(
        str(item.get("string") or "") for item in messages if isinstance(item, dict)
    ).strip()
    return data, message or None


def _needs_sat_retry(data: dict | None, transport: str) -> bool:
    if data and (
        data.get("smart_status")
        or data.get("ata_smart_attributes")
        or data.get("nvme_smart_health_information_log")
    ):
        return False
    return (transport or "").lower() == "usb"


def collect_drive_health(*, force: bool = False) -> dict[str, Any]:
    """SMART health for disks that expose SMART data.

    Devices with no SMART (typical USB flash sticks) are omitted so they do
    not trip the health button as an un-acknowledgeable failure. One stuck
    drive cannot stall the others.
    """
    global _drive_health_cache, _drive_health_cache_at
    now = time.time()
    if (
        not force
        and _drive_health_cache is not None
        and (now - _drive_health_cache_at) < _DRIVE_HEALTH_CACHE_TTL_SEC
    ):
        return _drive_health_cache

    generated = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        listed = subprocess.run(
            ["lsblk", "-J", "-d", "-b", "-o", "NAME,SIZE,MODEL,SERIAL,TRAN,TYPE,ROTA"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"generated_at": generated, "smartctl": True, "error": str(exc), "drives": []}
    try:
        devices = json.loads(listed.stdout or "{}").get("blockdevices") or []
    except json.JSONDecodeError:
        return {
            "generated_at": generated,
            "smartctl": True,
            "error": "lsblk returned no device list",
            "drives": [],
        }

    smartctl_ok = True
    silences = _load_drive_silences()
    drives: list[dict[str, Any]] = []
    for dev in devices:
        name = str(dev.get("name") or "")
        if dev.get("type") != "disk" or not name or name.startswith(_SKIP_DISK_PREFIXES):
            continue
        try:
            size = int(dev.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        transport = str(dev.get("tran") or "")
        path = f"/dev/{name}"
        data: dict | None = None
        err: str | None = None
        try:
            data, err = _smartctl_json(path, [])
            if _needs_sat_retry(data, transport):
                data, err = _smartctl_json(path, ["-d", "sat"])
            if (
                name.startswith("nvme")
                and data
                and not data.get("nvme_smart_health_information_log")
                and not data.get("smart_status")
            ):
                ctrl = re.match(r"(nvme\d+)", name)
                if ctrl:
                    data, err = _smartctl_json(f"/dev/{ctrl.group(1)}", [])
        except FileNotFoundError:
            smartctl_ok = False
            err = "smartctl is not installed (package smartmontools)"
        summary = summarize_smart(data, err)
        # USB sticks and other media often have no SMART at all. Including them
        # as non-silenceable "unavailable" failures is noise — only report
        # devices that actually returned SMART (USB HDD/SSD enclosures still
        # show up when -d sat works).
        if str(summary.get("assessment") or "") == "unavailable":
            continue
        drive = {
            "name": name,
            "path": path,
            "model": summary.get("model") or dev.get("model") or "",
            "serial": summary.get("serial") or dev.get("serial") or "",
            "size_bytes": size,
            "transport": transport,
            "rotational": bool(dev.get("rota")),
            "assessment": summary["assessment"],
            "summary": summary["summary"],
            "problems": summary["problems"],
            "attributes": summary["attributes"],
            "error_count": summary["error_count"],
            "recent_errors": summary["recent_errors"],
            "self_test": summary["self_test"],
            "temperature_c": summary["temperature_c"],
            "power_on_hours": summary["power_on_hours"],
        }
        drives.append(_apply_drive_silences(drive, silences))

    rank = {"passed": 0, "warning": 1, "unavailable": 2, "failing": 3}
    worst = "passed"
    for drive in drives:
        a = str(drive.get("assessment") or "unavailable")
        if rank.get(a, 0) > rank.get(worst, 0):
            worst = a
    if not drives:
        # No SMART-capable disks found (or smartctl missing / every probe failed).
        worst = "unavailable"

    result = {
        "generated_at": generated,
        "smartctl": smartctl_ok,
        "worst_assessment": worst,
        "drives": drives,
    }
    _drive_health_cache = result
    _drive_health_cache_at = now
    return result


class DriveHealthSilenceRequest(BaseModel):
    serial: str | None = None
    name: str | None = None
    model: str | None = None
    problem_id: str = Field(..., min_length=1, max_length=128)
    count: int = Field(..., ge=0)
    unmute: bool = False


@app.get("/system/drive-health")
def drive_health(refresh: bool = Query(False)) -> dict[str, Any]:
    """SMART assessment for every disk on this machine."""
    with _drive_health_lock:
        return collect_drive_health(force=bool(refresh))


@app.post("/system/drive-health/silence")
def drive_health_silence(req: DriveHealthSilenceRequest) -> dict[str, Any]:
    """Silence a non-critical warning at the current count (re-arms if it rises)."""
    problem_id = str(req.problem_id or "").strip()
    if not problem_id:
        raise HTTPException(status_code=400, detail="problem_id required")
    if not (req.serial or req.name):
        raise HTTPException(status_code=400, detail="serial or name required")

    with _drive_health_lock:
        items = _load_drive_silences()
        existing = _find_silence(
            items,
            serial=req.serial,
            name=req.name,
            model=req.model,
            problem_id=problem_id,
        )
        if req.unmute:
            if existing:
                items = [i for i in items if i is not existing]
                _save_drive_silences(items)
            _invalidate_drive_health_cache()
            return {"ok": True, "unmuted": True, "silences": items}

        # Only allow silencing problems currently reported as silenceable warnings.
        snapshot = collect_drive_health(force=True)
        match_drive = None
        match_problem = None
        want = _drive_match_key(req.serial, req.name, req.model)
        for drive in snapshot.get("drives") or []:
            if _drive_match_key(drive.get("serial"), drive.get("name"), drive.get("model")) != want:
                continue
            match_drive = drive
            for problem in drive.get("problems") or []:
                if str(problem.get("problem_id") or "") != problem_id:
                    continue
                match_problem = problem
                break
            break
        if not match_drive or not match_problem:
            raise HTTPException(status_code=404, detail="Drive warning not found")
        if not match_problem.get("silenceable") or match_problem.get("severity") != "warning":
            raise HTTPException(
                status_code=400,
                detail="Only non-critical (warning) counters can be silenced",
            )
        try:
            current = int(match_problem.get("count"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Warning has no countable baseline")
        baseline = max(int(req.count), current)
        entry = {
            "serial": match_drive.get("serial") or req.serial or "",
            "name": match_drive.get("name") or req.name or "",
            "model": match_drive.get("model") or req.model or "",
            "problem_id": problem_id,
            "silenced_count": baseline,
            "label": str(match_problem.get("text") or problem_id),
            "silenced_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        items = [
            i
            for i in items
            if not (
                str(i.get("problem_id") or "") == problem_id
                and _drive_match_key(i.get("serial"), i.get("name"), i.get("model")) == want
            )
        ]
        items.append(entry)
        _save_drive_silences(items)
        _invalidate_drive_health_cache()
        refreshed = collect_drive_health(force=True)
        return {"ok": True, "silence": entry, "drive_health": refreshed}


@app.post("/system/drive-health/silence-all")
def drive_health_silence_all() -> dict[str, Any]:
    """Silence every currently silenceable warning so the button goes green until counts rise."""
    with _drive_health_lock:
        snapshot = collect_drive_health(force=True)
        items = _load_drive_silences()
        added = 0
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for drive in snapshot.get("drives") or []:
            for problem in drive.get("problems") or []:
                if not problem.get("silenceable") or problem.get("severity") != "warning":
                    continue
                if problem.get("silenced"):
                    continue
                problem_id = str(problem.get("problem_id") or "").strip()
                if not problem_id:
                    continue
                try:
                    current = int(problem.get("count"))
                except (TypeError, ValueError):
                    continue
                want = _drive_match_key(
                    drive.get("serial"), drive.get("name"), drive.get("model")
                )
                items = [
                    i
                    for i in items
                    if not (
                        str(i.get("problem_id") or "") == problem_id
                        and _drive_match_key(
                            i.get("serial"), i.get("name"), i.get("model")
                        )
                        == want
                    )
                ]
                items.append(
                    {
                        "serial": drive.get("serial") or "",
                        "name": drive.get("name") or "",
                        "model": drive.get("model") or "",
                        "problem_id": problem_id,
                        "silenced_count": current,
                        "label": str(problem.get("text") or problem_id),
                        "silenced_at": now,
                    }
                )
                added += 1
        _save_drive_silences(items)
        _invalidate_drive_health_cache()
        refreshed = collect_drive_health(force=True)
        return {
            "ok": True,
            "silenced_count": added,
            "drive_health": refreshed,
            "summary": (
                f"Cleared {added} drive warning(s). "
                "The button stays green until a silenced counter rises or a new warning appears."
                if added
                else "No silenceable drive warnings to clear."
            ),
        }


@app.get("/system/worker-activity")
def worker_activity() -> dict[str, Any]:
    """Live sticky-worker jobs (endpoint → file + elapsed) for Files UI."""
    urls: list[str] = []
    seen: set[str] = set()
    for role in ("vision", "rag", "text"):
        for url in settings.resolved_ollama_urls(role=role):
            u = str(url).rstrip("/")
            if u and u not in seen:
                seen.add(u)
                urls.append(u)
    try:
        from marvinos_common.worker_activity import WorkerActivityStore

        store = WorkerActivityStore(settings.config_dir / "worker_activity.json")
        snap = store.snapshot(endpoints=urls)
        snap["source"] = "worker_activity"
        return snap
    except Exception as exc:
        # Keep the UI working even if the common package on the venv path is stale.
        log.info("worker_activity store unavailable err=%s; using raw json", exc)
        return _worker_activity_from_json(urls)


def _worker_activity_from_json(urls: list[str]) -> dict[str, Any]:
    from datetime import datetime, timezone

    path = settings.config_dir / "worker_activity.json"
    workers: dict[str, Any] = {}
    updated_at = None
    try:
        data = json.loads(path.read_text())
        updated_at = data.get("updated_at")
        raw = data.get("workers") or {}
        if isinstance(raw, dict):
            workers = raw
    except Exception:
        workers = {}
    now = datetime.now(timezone.utc)
    by_ep: dict[str, list[dict[str, Any]]] = {}
    for item in workers.values():
        if not isinstance(item, dict):
            continue
        url = str(item.get("endpoint") or "").rstrip("/")
        if not url:
            continue
        started = item.get("started_at")
        elapsed = None
        try:
            ts = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
            elapsed = max(0.0, (now - ts.astimezone(timezone.utc)).total_seconds())
        except Exception:
            pass
        by_ep.setdefault(url, []).append(
            {
                "role": item.get("role"),
                "path": item.get("path"),
                "filename": item.get("filename") or Path(str(item.get("path") or "")).name,
                "started_at": started,
                "elapsed_sec": None if elapsed is None else round(float(elapsed), 1),
            }
        )
    ordered = list(urls)
    seen = {u.rstrip("/") for u in ordered}
    for url in sorted(by_ep):
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return {
        "source": "worker_activity_json",
        "updated_at": updated_at,
        "endpoints": [
            {"url": u, "busy": bool(by_ep.get(u)), "jobs": by_ep.get(u, [])}
            for u in ordered
        ],
    }


_INTERACTIVE_DRAIN_SEC = 8.0


def _indexer_gpu_busy() -> bool:
    """True when an indexer worker is in a real GPU job, not just waiting."""
    try:
        # Ranking fleet URLs here made every interactive GPU hold wait on peer probes.
        snap = _worker_activity_from_json([])
    except Exception:
        return False
    for endpoint in snap.get("endpoints") or []:
        if not isinstance(endpoint, dict):
            continue
        for job in endpoint.get("jobs") or []:
            if not isinstance(job, dict):
                continue
            path = str(job.get("path") or "").strip()
            if path and path != "(waiting)":
                return True
    return False


def _drain_indexer_gpu(timeout: float = _INTERACTIVE_DRAIN_SEC) -> None:
    """Wait briefly for in-flight indexer GPU work after new claims are held."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        if not _indexer_gpu_busy():
            return
        time.sleep(0.25)


def _require_gpu_session_access() -> None:
    """Refuse Ollama work that does not belong to the active GPU session holder."""
    if gpu_session.blocks_current_request():
        raise HTTPException(
            status_code=429,
            detail="GPU reserved for an active voice session",
            headers={"Retry-After": "5"},
        )


@contextmanager
def _interactive_gpu_hold() -> Iterator[None]:
    _require_gpu_session_access()
    repo.begin_interactive_yield()
    try:
        _drain_indexer_gpu()
        yield
    finally:
        repo.end_interactive_yield()


def _search_needs_gpu(mode: str) -> bool:
    """RAG/Both embed the query; the LLM ranker currently runs only for Both."""
    return str(mode or "").strip().lower() in {"rag", "both"}


@app.get("/files/by-path")
def get_file_by_path(
    path: str = Query(...),
    include_deleted: bool = False,
    include_text: bool = False,
    max_chars: int = 20_000,
) -> dict[str, Any]:
    rec = repo.get_by_path(path, include_deleted=include_deleted)
    if not rec:
        raise HTTPException(status_code=404, detail="Not found")
    _require_path_access(rec.path)
    data = _enrich_file_record(rec)
    if include_text:
        text = rec.extracted_text or ""
        limit = max(0, int(max_chars))
        data["extracted_text"] = text[:limit]
        data["extracted_text_truncated"] = len(text) > limit
    return data


@app.get("/files/{file_id}")
def get_file(file_id: int) -> dict[str, Any]:
    rec = repo.get_by_id(file_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Not found")
    _require_path_access(rec.path)
    return _enrich_file_record(rec)


@app.get("/files/{file_id}/content")
def get_file_content(file_id: int) -> FileResponse:
    """Stream original file bytes (used for browser-resized image thumbnails)."""
    rec = repo.get_by_id(file_id)
    if not rec or rec.deleted:
        raise HTTPException(status_code=404, detail="Not found")
    _require_path_access(rec.path)
    # DB may store Docker mount paths (/host/home/...); resolve to host path for native.
    path = Path(to_host_path(rec.path))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File missing on disk")
    media = (rec.mime_type or "").strip() or "application/octet-stream"
    return FileResponse(
        path,
        media_type=media,
        filename=rec.filename or path.name,
        content_disposition_type="inline",
    )


@app.get("/files/{file_id}/text")
def get_file_text(
    file_id: int,
    max_chars: int = 20_000,
    include_deleted: bool = False,
) -> dict[str, Any]:
    rec = repo.get_by_id(file_id, include_deleted=include_deleted)
    if not rec:
        raise HTTPException(status_code=404, detail="Not found")
    _require_path_access(rec.path)
    text = rec.extracted_text or ""
    return {
        "id": rec.id,
        "path": rec.path,
        "text": text[:max_chars],
        "truncated": len(text) > max_chars,
    }


class SimilarEntitiesRequest(BaseModel):
    path: str | None = None
    file_id: int | None = None
    kind: Literal["person", "object"] | None = None
    limit: int = Field(default=25, ge=1, le=100)


@app.get("/files/{file_id}/similar-entities")
def similar_entities_for_file(
    file_id: int,
    kind: Literal["person", "object"] | None = None,
    limit: int = Query(25, ge=1, le=100),
) -> dict[str, Any]:
    rec = repo.get_by_id(file_id)
    if not rec or not rec.id:
        raise HTTPException(status_code=404, detail="Not found")
    _require_path_access(rec.path)
    return _similar_entities(rec.id, kind=kind, limit=limit, source_path=rec.path)


@app.post("/search/by-entities")
def search_by_entities(req: SimilarEntitiesRequest) -> dict[str, Any]:
    rec = None
    if req.file_id is not None:
        rec = repo.get_by_id(req.file_id)
    elif req.path:
        rec = repo.get_by_path(req.path)
    if not rec or not rec.id:
        raise HTTPException(status_code=404, detail="Source file not found")
    _require_path_access(rec.path)
    return _similar_entities(
        rec.id, kind=req.kind, limit=req.limit, source_path=rec.path
    )


def _similar_entities(
    file_id: int,
    *,
    kind: str | None,
    limit: int,
    source_path: str,
) -> dict[str, Any]:
    entities = repo.list_visual_entities_for_file(file_id)
    if kind:
        entities = [e for e in entities if e.get("kind") == kind]
    entity_ids = list(dict.fromkeys(str(e["entity_id"]) for e in entities if e.get("entity_id")))
    hits = repo.files_sharing_entity_ids(
        entity_ids,
        exclude_file_id=file_id,
        kind=kind,
        limit=limit,
    )
    results = []
    for h in hits:
        if not _principal_may_read(h.path):
            continue
        item = enrich_hit(_hit_from_record(h, sources=["entities"]))
        results.append(item.model_dump())
    return {
        "source_path": source_path,
        "source_file_id": file_id,
        "entity_ids": entity_ids,
        "kind": kind,
        "results": results,
        "count": len(results),
    }


@app.get("/search", response_model=SearchResponse)
def search(
    q: str = Query(..., min_length=1),
    mode: Literal["filesystem", "rag", "both"] = "filesystem",
    # Soft ceiling: practical single-directory size on ext4 for symlink staging.
    limit: int = Query(20, ge=1, le=10_000_000),
    rank: bool = True,
    build_context: bool = False,
    scope: Literal["local", "fleet"] = "local",
    restrict_path: str | None = None,
) -> SearchResponse:
    scoped = _normalize_restrict_path(restrict_path)

    def _run() -> SearchResponse:
        return _run_search(
            q=q,
            mode=mode,
            limit=limit,
            rank=rank,
            build_context=build_context,
            force_rank=False,
            scope=scope,
            restrict_path=scoped,
        )

    if _search_needs_gpu(mode):
        with _interactive_gpu_hold():
            return _run()
    return _run()


def _search_fetch_pool(limit: int, *, oversample: bool = False) -> int:
    """How many candidates to pull before ACL / media filtering.

    Must scale with ``limit`` — older hard caps of 100/200 made “all results”
    stop around ~99 hits. Do **not** multiply already-huge limits (e.g. 10M×10);
    that pins the single-worker file-api for minutes and looks “stuck”.
    """
    cap = 10_000_000
    base = max(1, min(int(limit), cap))
    if not oversample:
        return base
    # Small pages: oversample so ACL/media filtering can still fill the page.
    if base <= 500:
        mult = 10 if settings.enforce_user_access else 8
        return min(max(base * mult, base), cap)
    return base


def _search_fleet_replicas(
    query: str,
    *,
    limit: int,
    content_types: list[str] | None = None,
) -> list[SearchHit]:
    """Search peer SQLite replicas (locally on thick nodes, or via lightest thick node on thin)."""
    from marvinos_common import fleet_roster, fleet_router, fleet_sync_state

    lim = max(1, min(int(limit), 200))
    principal = get_current_principal()
    user_clean = str(getattr(principal, "username", "") or "").strip() if settings.enforce_user_access else ""
    me = fleet_roster.my_node_id()
    names_by_id = {
        str(m.get("node_id") or ""): str(m.get("name") or m.get("node_id") or "")
        for m in fleet_roster.load_members(active_only=False)
        if m.get("node_id")
    }
    out: list[SearchHit] = []
    local_replicas = fleet_sync_state.list_replica_dbs()
    if local_replicas:
        for nid, rpath in local_replicas:
            if me and nid == me:
                continue
            hname = names_by_id.get(nid) or nid
            try:
                r = FSIRepository(rpath)
                for rec, score in r.search_fts(query, limit=lim, content_types=content_types):
                    if user_clean and path_is_foreign_home(rec.path, user_clean):
                        continue
                    hit = _hit_from_record(rec, sources=["fleet"], fts_score=score)
                    hit.host_id = nid
                    hit.host_name = hname
                    out.append(hit)
            except Exception:
                continue
        return out

    # Thin client (no local replicas): dispatch to lightest healthy thick node
    for ep in fleet_router.rank_endpoints("sql"):
        if ep.is_local or not ep.gateway_base:
            continue
        try:
            with httpx.Client(timeout=15.0, verify=ep.verify_tls) as client:
                resp = client.get(
                    f"{ep.gateway_base}/peer/fleet/search",
                    headers=ep.headers,
                    params={
                        "q": query,
                        "limit": lim,
                        "user": user_clean,
                        "exclude_node_id": me,
                    },
                )
            if resp.status_code == 200:
                fleet_router.mark_healthy(ep.gateway_base)
                for item in (resp.json() or {}).get("hits") or []:
                    if not isinstance(item, dict) or not item.get("path"):
                        continue
                    out.append(
                        SearchHit(
                            id=item.get("id"),
                            path=str(item["path"]),
                            filename=str(item.get("filename") or Path(str(item["path"])).name),
                            mime_type=item.get("mime_type"),
                            size=item.get("size"),
                            modified_time=item.get("modified_time"),
                            document_date=item.get("document_date"),
                            summary=item.get("summary"),
                            fact_card=item.get("fact_card"),
                            tags=item.get("tags"),
                            content_type=item.get("content_type"),
                            processing_status=item.get("processing_status"),
                            sha256=item.get("sha256"),
                            sources=["fleet"],
                            fts_score=item.get("fts_score"),
                            host_id=item.get("host_id"),
                            host_name=item.get("host_name"),
                        )
                    )
                return out
            fleet_router.mark_failed(ep.gateway_base)
        except Exception:
            fleet_router.mark_failed(ep.gateway_base)
    return out


def _widen_deep_selection(selected: list[str], pool: list[SearchHit], query: str) -> list[str]:
    """Add more relevant documents for a deep-thinking answer."""
    out = list(dict.fromkeys(p for p in selected if p))
    if len(out) >= _DEEP_SOURCES:
        return out
    by_path = {h.path: h for h in pool}
    picked = [by_path[p] for p in out if p in by_path]
    docs_only = bool(picked) and not any(_is_media_hit(h) for h in picked)
    no_code = bool(picked) and not any(_looks_like_code_file(h) for h in picked)
    scores = [float(h.rag_score) for h in pool if h.rag_score is not None]
    best = max(scores) if scores else 0.0
    subject = _subject_tokens(query)
    have_subj_resume = len(subject) >= 2 and any(_subject_named_resume(h, query) for h in picked)
    seen = set(out)
    words = [t.lower() for t in subject if len(t) >= 4]
    extra: list[tuple[float, str]] = []
    for hit in pool:
        if not hit.path or hit.path in seen or hit.hidden_duplicate:
            continue
        if docs_only and _is_media_hit(hit):
            continue
        if no_code and _looks_like_code_file(hit):
            continue
        if _foreign_resume_for_subject(hit, query, have_subject_resume=have_subj_resume):
            continue
        ratio = float(hit.rag_score) / best if hit.rag_score is not None and best > 0 else 0.0
        body = f"{hit.filename or ''} {hit.summary or ''} {hit.fact_card or ''}".lower()
        overlap = sum(1 for w in words if w in body)
        mentions = _mentions_query_subject(hit, query)
        if not (mentions or ratio >= 0.7 or (overlap and ratio >= 0.6)):
            continue
        extra.append((ratio + 0.1 * overlap + (0.2 if mentions else 0.0), hit.path))
        seen.add(hit.path)
    extra.sort(key=lambda row: row[0], reverse=True)
    out.extend(path for _, path in extra[: _DEEP_SOURCES - len(out)])
    return out


def _run_search(
    *,
    q: str,
    mode: Literal["filesystem", "rag", "both"],
    limit: int,
    rank: bool,
    build_context: bool,
    force_rank: bool,
    rank_query: str | None = None,
    semantic_q: str | None = None,
    scope: Literal["local", "fleet"] = "local",
    prefer_doc_classes: list[str] | None = None,
    restrict_path: str | None = None,
    deep: bool = False,
) -> SearchResponse:
    fsi_hits: list[SearchHit] = []
    rag_hits: list[SearchHit] = []
    ranking_query = (rank_query or q).strip() or q
    rag_query = (semantic_q or ranking_query).strip() or q
    media_types = _media_content_types_for_query(ranking_query) or _media_content_types_for_query(q)
    # When filtering by media type, search subject tokens (not "pictures"/"song").
    keyword_q = _query_without_media_intent(q) if media_types else q
    if media_types and not keyword_q.strip():
        keyword_q = q

    path_exact = None
    path_prefix = None
    if restrict_path:
        if _restrict_is_directory(restrict_path):
            path_prefix = restrict_path
        else:
            path_exact = restrict_path
        # A path scope is local to this machine.
        scope = "local"

    if mode in ("filesystem", "both"):
        # Oversample FTS so ACL / fuzzy subject-keyword filtering still fills the page.
        fts_pool = _search_fetch_pool(limit, oversample=True)
        for rec, score in repo.search_fts(
            keyword_q,
            limit=fts_pool,
            content_types=media_types,
            path_prefix=path_prefix,
            path_exact=path_exact,
        ):
            fsi_hits.append(_hit_from_record(rec, sources=["fsi"], fts_score=score))
        # Filename matches only for explicit media queries (album/photo names).
        # Person/topic search is fact-card subjects/keywords only (no filename).
        if media_types:
            seen_paths = {h.path for h in fsi_hits}
            for rec in repo.search_filename_matches(
                keyword_q,
                limit=max(limit, 25),
                content_types=media_types,
                path_prefix=path_prefix,
                path_exact=path_exact,
            ):
                if rec.path in seen_paths:
                    continue
                fsi_hits.append(_hit_from_record(rec, sources=["fsi"]))
                seen_paths.add(rec.path)
        fsi_hits = _filter_hits_for_user(fsi_hits)
        if scope == "fleet":
            fleet_hits = _search_fleet_replicas(
                keyword_q, limit=min(limit, 100), content_types=media_types
            )
            seen_keys = {(h.host_id or "", h.path) for h in fsi_hits}
            for fh in fleet_hits:
                key = (fh.host_id or "", fh.path)
                if key not in seen_keys:
                    seen_keys.add(key)
                    fsi_hits.append(fh)

    if mode in ("rag", "both"):
        # Oversample when filtering to media so Qdrant text noise doesn't empty the page.
        rag_limit = _search_fetch_pool(
            limit, oversample=bool(media_types) or settings.enforce_user_access
        )
        # Prefer subject text for embeddings when the cue is only media-type words.
        embed_q = (
            _query_without_media_intent(rag_query) if media_types else rag_query
        ).strip() or rag_query
        rag_hits = _qdrant_search(embed_q, limit=rag_limit, restrict_path=restrict_path)
        if media_types:
            rag_hits = _filter_hits_by_media_types(rag_hits, media_types)
            # Qdrant only embeds text/docs; for rag-only, pull media via FTS
            # (fact cards / filenames). In "both", filesystem branch already did FTS.
            if mode == "rag":
                seen_paths = {h.path for h in rag_hits}
                fts_pool = _search_fetch_pool(limit, oversample=True)
                for rec, score in repo.search_fts(
                    keyword_q,
                    limit=fts_pool,
                    content_types=media_types,
                    path_prefix=path_prefix,
                    path_exact=path_exact,
                ):
                    if rec.path in seen_paths:
                        continue
                    rag_hits.append(
                        _hit_from_record(rec, sources=["fsi", "rag"], fts_score=score)
                    )
                    seen_paths.add(rec.path)
                for rec in repo.search_filename_matches(
                    keyword_q,
                    limit=max(limit, 25),
                    content_types=media_types,
                    path_prefix=path_prefix,
                    path_exact=path_exact,
                ):
                    if rec.path in seen_paths:
                        continue
                    rag_hits.append(_hit_from_record(rec, sources=["fsi", "rag"]))
                    seen_paths.add(rec.path)
                rag_hits = _filter_hits_for_user(rag_hits)
        rag_hits = _filter_hits_for_restrict_path(rag_hits, restrict_path)

    # Merge / dedupe by path
    merged: dict[str, SearchHit] = {}
    for hit in fsi_hits + rag_hits:
        if hit.path in merged:
            existing = merged[hit.path]
            existing.sources = sorted(set(existing.sources + hit.sources))
            if hit.fts_score is not None:
                existing.fts_score = hit.fts_score
            if hit.rag_score is not None:
                existing.rag_score = hit.rag_score
            if not existing.summary and hit.summary:
                existing.summary = hit.summary
            if not existing.content_type and hit.content_type:
                existing.content_type = hit.content_type
            if not existing.mime_type and hit.mime_type:
                existing.mime_type = hit.mime_type
        else:
            merged[hit.path] = hit

    candidates = list(merged.values())
    candidates = _filter_hits_for_restrict_path(candidates, restrict_path)
    candidates = _filter_hits_by_media_types(candidates, media_types)
    # Prefer content/fact-card matches before ranker / default FTS order.
    # (No resume filename injection — content beats basename.)
    if mode == "both":
        _sort_both_hits(candidates, ranking_query)
    elif mode == "rag":
        _sort_rag_hits(candidates, ranking_query, media_types)
    else:
        _sort_filesystem_hits(candidates, ranking_query)
    if not media_types:
        candidates = _demote_media_for_person_query(candidates, ranking_query)
    selected_paths: list[str] = []
    context: str | None = None

    # Ask (force_rank): skip the LLM pairwise bubble ranker. It was O(n²) slow and
    # promoted Facebook/HTML noise over entity-matching invoices/resumes. Use a
    # simple entity-coverage + FTS/RAG heuristic, then pack with _both_mode_selected.
    if force_rank and mode in ("both", "filesystem", "rag"):
        candidates.sort(key=lambda h: _ask_simple_rank_key(h, ranking_query))
        should_rank = False
    else:
        should_rank = rank and candidates and (force_rank or mode == "both")
    ranker_budget = 80
    if should_rank and len(candidates) > 2000:
        log.info(
            "skipping ranker for large result set count=%s limit=%s",
            len(candidates),
            limit,
        )
        should_rank = False
    if should_rank:
        try:
            rank_slice = candidates[:ranker_budget]
            with httpx.Client(timeout=600.0) as client:
                payload = {
                    "user_query": ranking_query,
                    "candidates": [c.model_dump() for c in rank_slice],
                    "limit": min(limit, ranker_budget),
                    "strategy": "batch",
                }
                rank_headers = {}
                lease = gpu_session.current_request_lease()
                if lease:
                    rank_headers[gpu_session.LEASE_HEADER] = lease
                resp = client.post(
                    f"{settings.ranker_url.rstrip('/')}/rank",
                    json=payload,
                    headers=rank_headers or None,
                )
                resp.raise_for_status()
                data = resp.json()
                ranked_hits: list[SearchHit] = []
                for item in data.get("ranked", []):
                    base = merged.get(item["path"])
                    ranked_hits.append(
                        SearchHit(
                            id=item.get("id") or (base.id if base else None),
                            path=item["path"],
                            filename=item.get("filename")
                            or (base.filename if base else Path(item["path"]).name),
                            mime_type=base.mime_type if base else None,
                            size=base.size if base else None,
                            modified_time=base.modified_time if base else None,
                            document_date=base.document_date if base else None,
                            summary=item.get("summary") or (base.summary if base else None),
                            fact_card=base.fact_card if base else None,
                            tags=base.tags if base else None,
                            content_type=base.content_type if base else None,
                            processing_status=base.processing_status if base else None,
                            sha256=base.sha256 if base else None,
                            hidden_duplicate=base.hidden_duplicate if base else None,
                            sources=item.get("sources") or (base.sources if base else []),
                            fts_score=base.fts_score if base else None,
                            rag_score=base.rag_score if base else None,
                            relevance_score=item.get("relevance_score"),
                            rationale=item.get("rationale"),
                            selected=item.get("selected"),
                        )
                    )
                # Never wipe candidates if the ranker returns an empty list.
                if ranked_hits:
                    ranked_hits = _filter_hits_by_media_types(ranked_hits, media_types)
                    ranked_paths = {h.path for h in ranked_hits}
                    rest = [c for c in candidates if c.path not in ranked_paths]
                    candidates = ranked_hits + rest
                    selected_paths = data.get("selected_paths") or [
                        h.path for h in ranked_hits if h.selected
                    ]
                    if media_types:
                        selected_paths = [
                            p
                            for p in selected_paths
                            if (h := merged.get(p)) is not None
                            and _hit_matches_content_types(h, media_types)
                        ]
                else:
                    log.info("ranker returned no ranked items; keeping merged candidates")
        except Exception as exc:
            log.info(f"ranker unavailable; returning merged candidates err={exc}")
            if mode == "filesystem":
                _sort_filesystem_hits(candidates, ranking_query)
            elif mode == "rag":
                _sort_rag_hits(candidates, ranking_query, media_types)
            elif mode == "both":
                _sort_both_hits(candidates, ranking_query)
    elif mode == "filesystem":
        _sort_filesystem_hits(candidates, ranking_query)
    elif mode == "rag":
        _sort_rag_hits(candidates, ranking_query, media_types)
    elif mode == "both" and not force_rank:
        _sort_both_hits(candidates, ranking_query)

    # Pool for Ask selection follows the heuristic / ranked candidate order.
    merged_pool = list(candidates)
    if media_types:
        merged_pool = _filter_hits_by_media_types(merged_pool, media_types)

    if mode == "both":
        # Ask: expansive retrieval for ranking, then a tight packed evidence set.
        # Search limit stays large (64+); packing must not pass all of that to the LLM.
        select_limit = (
            (_DEEP_SOURCES if deep else min(max(limit, 8), 12))
            if force_rank
            else (4 if build_context else min(max(limit, 4), 6))
        )
        selected_paths = _both_mode_selected(
            merged_pool,
            ranking_query,
            ranker_selected=selected_paths,
            per_channel=4 if deep else 2,
            limit=select_limit,
            prefer_doc_classes=prefer_doc_classes,
        )
        if deep and force_rank:
            selected_paths = _widen_deep_selection(selected_paths, merged_pool, ranking_query)
        # Ensure selected docs stay visible in results even if ranker truncated them.
        by_path = {c.path: c for c in candidates}
        for path in selected_paths:
            if path not in by_path and path in merged:
                candidates.append(merged[path])
                by_path[path] = merged[path]
        # Selected first, then simple entity/FTS order (no LLM relevance scores).
        selected_set = set(selected_paths)
        candidates.sort(
            key=lambda h: (
                0 if h.path in selected_set else 1,
                *_ask_simple_rank_key(h, ranking_query),
            )
        )
        for c in candidates:
            c.selected = c.path in selected_set

    if mode == "filesystem" and force_rank:
        # Ask on filesystem: keep a gallery of strong filename / image matches
        # instead of a single ranker pick.
        select_limit = max(limit, 16)
        selected_paths = _filesystem_ask_selected(
            merged_pool,
            ranking_query,
            ranker_selected=selected_paths,
            limit=select_limit,
        )
        by_path = {c.path: c for c in candidates}
        for path in selected_paths:
            if path not in by_path and path in merged:
                candidates.append(merged[path])
                by_path[path] = merged[path]
        selected_set = set(selected_paths)
        candidates.sort(
            key=lambda h: (
                0 if h.path in selected_set else 1,
                0 if _is_strong_filename_hit(h, ranking_query) else 1,
                -_filename_query_boost(ranking_query, h.filename or ""),
                -(h.relevance_score or 0.0),
                h.fts_score if h.fts_score is not None else 999.0,
            )
        )
        for c in candidates:
            c.selected = c.path in selected_set

    candidate_count = len(candidates)
    match_count = _search_match_count(mode, fsi_hits, rag_hits, candidate_count)
    candidates = candidates[:limit]
    candidates = [enrich_hit(c) for c in candidates]
    # Large "all results" payloads were ~20MB (fact cards/tags) and pinned the
    # single-worker API + desktop UI; details load on demand via GET /files/{id}.
    # Summaries are kept whole: they're the only text the list shows, and cutting
    # them made vision descriptions look truncated.
    if len(candidates) > 200:
        for hit in candidates:
            hit.fact_card = None
            hit.tags = None
            hit.sha256 = None
            hit.rationale = None

    if not selected_paths:
        selected_paths = [c.path for c in candidates if c.selected]
    if not selected_paths and candidates:
        # Default: top few hits for context packing
        selected_paths = [c.path for c in candidates[:3]]
        for c in candidates[:3]:
            c.selected = True
    if deep and force_rank and mode == "rag" and selected_paths:
        selected_paths = _widen_deep_selection(selected_paths, candidates, ranking_query)
        chosen = set(selected_paths)
        for c in candidates:
            c.selected = c.path in chosen

    if build_context and (selected_paths or candidates):
        paths = selected_paths or [c.path for c in candidates[:3]]
        try:
            with httpx.Client(timeout=120.0) as client:
                resp = client.post(
                    f"{settings.context_builder_url.rstrip('/')}/build",
                    json={"user_query": ranking_query, "paths": paths, "max_chars": 24_000},
                )
                if resp.status_code == 200:
                    context = resp.json().get("assembled_context")
                    selected_paths = paths
        except Exception as exc:
            log.info(f"context builder unavailable err={exc}")

    return SearchResponse(
        query=q,
        mode=mode,
        results=candidates,
        selected_paths=selected_paths,
        context=context,
        candidate_count=candidate_count,
        match_count=match_count,
    )


class AskHistoryTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1)


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1)
    mode: Literal["filesystem", "rag", "both", "web", "rag-web", "auto", "host-diagnosis"] = "both"
    diagnose_unit: str | None = None
    limit: int = Field(12, ge=1, le=40)
    reuse_paths: list[str] = Field(default_factory=list)
    reuse_context: str = ""
    history: list[AskHistoryTurn] = Field(default_factory=list)
    search_again: bool = False
    # Desktop wake word / spoken name (e.g. hostname). Not a retrieval subject.
    assistant_name: str | None = None
    # Recognized speaker for a voice ask. Used only as a form of address.
    speaker_name: str | None = None
    scope: Literal["local", "fleet"] = "local"
    # When set, Ask and RAG stay inside this file or folder.
    restrict_path: str | None = None
    # Optional plan from POST /ask/prepare so Chat can acknowledge before RAG.
    retrieval_plan: dict[str, Any] | None = None
    # Deep thinking gathers context here and answers with Magnitude afterwards.
    _defer_answer: bool = PrivateAttr(default=False)
    # Chat model chosen for this conversation.
    _answer_model: str = PrivateAttr(default="")


def _deferring_answer(req: Any) -> bool:
    return bool(getattr(req, "_defer_answer", False))


def _answer_model_for(req: Any) -> str:
    return getattr(req, "_answer_model", "") or settings.answer_model.strip() or settings.summary_model


_DEEP_CONTEXT_CHARS = 72_000
_DEEP_SOURCES = 24


def _assistant_name_tokens(name: str | None) -> set[str]:
    raw = (name or "").strip().lower()
    if not raw:
        return set()
    parts = [p for p in re.split(r"[^a-z0-9]+", raw) if len(p) >= 2]
    collapsed = re.sub(r"[^a-z0-9]+", "", raw)
    out = set(parts)
    if collapsed:
        out.add(collapsed)
    return out


def _flex_name_pattern(name: str) -> str:
    compact = re.sub(r"[^a-z0-9]+", "", (name or "").lower())
    if len(compact) >= 2:
        return r"[\s\-']*".join(re.escape(ch) for ch in compact)
    return re.escape(name or "").replace(r"\ ", r"[\s\-]*")


def _strip_assistant_name(text: str, name: str | None) -> str:
    words = (text or "").strip()
    key = (name or "").strip()
    if not words or not key:
        return words
    pattern = _flex_name_pattern(key)
    cleaned = re.sub(rf"(?:^|[^\w]){pattern}(?:$|[^\w])", " ", words, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.:;-")
    if cleaned:
        return cleaned
    return words


class AskPrepareResponse(BaseModel):
    action: Literal["search", "clarify", "local"]
    question: str
    acknowledgment: str = ""
    clarify_question: str = ""
    retrieval_plan: dict[str, Any] | None = None


class AskResponse(BaseModel):
    question: str
    mode: str
    answer: str
    selected_paths: list[str] = Field(default_factory=list)
    results: list[SearchHit] = Field(default_factory=list)
    context_chars: int = 0
    assembled_context: str = ""
    reused_sources: bool = False
    reused_context: bool = False
    local_intent: str | None = None
    opened_path: str | None = None
    citations: list[dict[str, str]] = Field(default_factory=list)
    grounded: bool = True
    # Diagnostics for Chat transcript / RAG debugging
    retrieval_query: str | None = None
    question_for_retrieval: str | None = None
    fts_tokens: list[str] = Field(default_factory=list)
    subject_tokens: list[str] = Field(default_factory=list)
    retrieval_plan: dict[str, Any] | None = None
    prefer_doc_classes: list[str] = Field(default_factory=list)
    search_again: bool = False
    scope: str | None = None
    answer_model: str | None = None


AskStepCallback = Callable[[dict[str, Any]], None]

from search_narrow import (
    ENORMOUS_HIT_THRESHOLD as _ENORMOUS_HIT_THRESHOLD,
    narrow_search_question as _narrow_search_question,
    search_needs_narrowing as _search_needs_narrowing,
)


def _search_match_count(
    mode: str,
    fsi_hits: list[SearchHit],
    rag_hits: list[SearchHit],
    candidate_count: int,
) -> int:
    fts_count = len({hit.path for hit in fsi_hits if hit.path})
    rag_close = 0
    scores = [float(hit.rag_score) for hit in rag_hits if hit.rag_score is not None]
    if scores:
        best = max(scores)
        if best > 0:
            rag_close = sum(1 for score in scores if score >= best * 0.9)
    if mode == "filesystem":
        return max(fts_count, candidate_count)
    if mode == "rag":
        return rag_close
    if fts_count:
        return fts_count
    return rag_close


def _clarify_ask_response(
    req: AskRequest,
    *,
    question_for_retrieval: str,
    clarify: str,
    retrieval_plan: Any = None,
    fts_tokens: list[str] | None = None,
    subject: list[str] | None = None,
) -> AskResponse:
    plan_status = None
    if retrieval_plan is not None and hasattr(retrieval_plan, "as_status"):
        plan_status = retrieval_plan.as_status()
    elif isinstance(retrieval_plan, dict):
        plan_status = retrieval_plan
    return AskResponse(
        question=req.question,
        mode=req.mode,
        answer=clarify,
        selected_paths=[],
        results=[],
        context_chars=0,
        assembled_context="",
        reused_sources=False,
        reused_context=False,
        local_intent="clarify",
        grounded=True,
        retrieval_query=None,
        question_for_retrieval=question_for_retrieval,
        fts_tokens=list(fts_tokens or []),
        subject_tokens=list(subject or []),
        retrieval_plan=plan_status,
        prefer_doc_classes=[],
        search_again=bool(req.search_again),
        scope=getattr(req, "scope", None) or "local",
        answer_model=settings.ranking_model.strip() or settings.summary_model,
    )


_HEALTH_INTENT_RE = re.compile(
    r"(?:"
    r"\bhow\s+are\s+you(?:\s+doing)?(?:\s+today)?\b"
    r"|\bhow(?:'s|\s+is)\s+it\s+going\b"
    r"|\bhow\s+do\s+you\s+feel\b"
    r"|\bare\s+you\s+(?:ok|okay|alright|well|healthy)\b"
    r"|\bwhat(?:'s|\s+is)\s+your\s+(?:status|health|load|condition)\b"
    r"|\b(?:system|resource|health)\s+(?:status|health|load|check)\b"
    r"|\bhow(?:'s|\s+is)\s+(?:your\s+)?(?:health|system|load)\b"
    r")",
    re.IGNORECASE,
)

_OPEN_INTENT_RE = re.compile(
    r"(?:"
    r"\b(?:show|open|display|play|launch|view)\b"
    r"|\bbring\s+up\b"
    r"|\bpull\s+up\b"
    r"|\blet\s+me\s+(?:see|hear|watch)\b"
    r"|\bcan\s+you\s+(?:show|open|play|display|find)\b"
    r")",
    re.IGNORECASE,
)

_OPEN_QUERY_NOISE_RE = re.compile(
    r"\b(?:"
    r"please|now|for\s+me|me|my|the|a|an|this|that|those|these|"
    r"file|files|document|documents|copy|copies|"
    r"most\s+recent|latest|newest|recent|current|"
    r"on\s+(?:screen|the\s+screen)|with\s+the\s+default\s+app"
    r")\b",
    re.IGNORECASE,
)

_FILEISH_INTENT_RE = re.compile(
    r"(?:"
    r"\b(?:find|search|locate|look\s+up|look\s+for)\b"
    r"|\b(?:show|open|play|display|launch|view|bring\s+up|pull\s+up)\b"
    r"|\b(?:resume|cv|document|documents|file|files|folder|folders|pdf|"
    r"photo|photos|picture|pictures|image|images|video|videos|music|song|songs|"
    r"invoice|invoices|receipt|receipts|statement|statements|timesheet|nda)\b"
    r"|\bin\s+my\s+(?:files|documents|downloads|photos|folders)\b"
    r"|\bfrom\s+my\s+(?:disk|drive|computer|files)\b"
    r"|\bwhat(?:'s|\s+is)\s+in\b"
    r"|\bare\s+there\s+(?:any\s+)?(?:invoices?|receipts?|statements?|files?|documents?|photos?)\b"
    r")",
    re.IGNORECASE,
)

_CASUAL_CHAT_RE = re.compile(
    r"(?:"
    r"\b(?:hello|hi|hey|thanks|thank\s+you|good\s+(?:morning|afternoon|evening|night))\b"
    r"|\bwhat\s+can\s+you\s+do\b"
    r"|\bwho\s+are\s+you\b"
    r"|\btell\s+me\s+a\s+joke\b"
    r"|\blet'?s\s+(?:chat|talk)\b"
    r"|\bwhat\s+do\s+you\s+think\b"
    r"|\bhow\s+was\s+your\s+(?:day|night)\b"
    r"|\b(?:sounds?|seems?)\b"
    r"|\bto\s+(?:me|you)\b"
    r"|\b(?:i\s+think|i\s+feel|i\s+guess)\b"
    r"|\b(?:that(?:'s|\s+is)\s+not|i\s+meant)\b"
    r"|\b(?:does|did|do|would|could)\s+(?:it|that|this|you)\b"
    r")",
    re.IGNORECASE,
)
_FACTUAL_LOOKUP_RE = re.compile(
    r"(?:"
    r"\btell\s+me\b"
    r"|\b(?:search|find|look\s+up|look\s+for|locate)\b"
    r"|\b(?:history|adoption|weather|forecast|temperature|tomorrow|tonight)\b"
    r"|\b(?:who|what|where|when|why|how)\b"
    r"|\b(?:explain|describe|define|compare|summar(?:y|ize)|list)\b"
    r")",
    re.IGNORECASE,
)
_FILE_REQUEST_RE = re.compile(
    r"(?:"
    r"\b(?:find|search|locate|look\s+up|look\s+for|show|open|play|display)\b"
    r"|\bdo\s+you\s+have\b"
    r"|\bare\s+there\s+(?:any\s+)?(?:invoices?|receipts?|statements?|files?|documents?|photos?)\b"
    r")",
    re.IGNORECASE,
)
_CONVERSATION_PLAN_RE = re.compile(
    r"\b(?:personal|conversation|conversational|chat|chit[\s-]?chat|small\s+talk|"
    r"opinion|greeting|interaction|reaction)\b",
    re.IGNORECASE,
)
_INFO_REQUEST_RE = re.compile(
    r"(?:"
    r"\btell\s+me\b"
    r"|\b(?:history|adoption|adopted|timeline|origins?)\b"
    r"|\b(?:explain|describe|define|compare)\b"
    r"|\b(?:who|what|where|when|why|how|about|summar(?:y|ize)|list)\b"
    r")",
    re.IGNORECASE,
)
_NAMED_TOPIC_SKIP = frozenset(
    {
        "tell",
        "give",
        "show",
        "find",
        "look",
        "search",
        "can",
        "could",
        "would",
        "should",
        "please",
        "what",
        "where",
        "when",
        "why",
        "how",
        "who",
        "is",
        "are",
        "was",
        "were",
        "do",
        "does",
        "did",
        "the",
        "this",
        "that",
        "these",
        "those",
        "my",
        "our",
        "your",
        "okay",
        "ok",
        "yes",
        "no",
        "thanks",
        "thank",
        "hello",
        "hi",
        "hey",
        "sure",
    }
)


def _has_named_topic(text: str) -> bool:
    raw = text or ""
    if re.search(r"\b[A-Z]{2,}[A-Za-z0-9]*\b|\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b", raw):
        return True
    for match in re.finditer(r"\b([A-Z][a-z]{2,})\b", raw):
        if match.group(1).lower() not in _NAMED_TOPIC_SKIP:
            return True
    return False


def _is_health_intent(question: str) -> bool:
    return bool(_HEALTH_INTENT_RE.search(question or ""))


def _is_open_intent(question: str) -> bool:
    text = (question or "").strip()
    if not text or not _OPEN_INTENT_RE.search(text):
        return False
    # A folder of every matching picture or file is a results-folder request.
    if re.search(
        r"\b(?:all|every)\b.{0,32}\b(?:pictures?|photos?|images?|files?|results?)\b",
        text,
        re.IGNORECASE,
    ) or re.search(
        r"\b(?:open|show|see|display)\b.{0,40}\bfolder\b.{0,40}"
        r"\b(?:pictures?|photos?|images?|files?|results?)\b",
        text,
        re.IGNORECASE,
    ) or re.search(
        r"\b(?:pictures|photos|images|files)\b",
        text,
        re.IGNORECASE,
    ):
        return False
    # Pure status questions should not also trigger open.
    if _is_health_intent(text) and not re.search(
        r"\b(?:show|open|play|display)\b.+\b(?:file|resume|photo|video|music|pdf)\b",
        text,
        re.IGNORECASE,
    ):
        return False
    # Must look like a file/media request, not "show me how photosynthesis works".
    if not re.search(
        r"\b(?:resume|cv|document|file|folder|pdf|photo|picture|image|video|music|song|movie|clip|download|desktop)\b",
        text,
        re.IGNORECASE,
    ) and not re.search(r"\b(?:my|the)\s+\w+\.(?:pdf|docx?|png|jpe?g|mp3|mp4|wav|txt)\b", text, re.IGNORECASE):
        # Still allow short open forms like "open budget spreadsheet" via noun after verb.
        if not re.search(r"\b(?:show|open|play|display|launch|view)\b\s+(?:me\s+)?(?:my\s+)?[\w\- ]{1,40}$", text, re.IGNORECASE):
            return False
    return True


def _is_fileish_intent(question: str) -> bool:
    return bool(_FILEISH_INTENT_RE.search(question or ""))


def _is_casual_chat_intent(question: str) -> bool:
    text = (question or "").strip()
    if not text:
        return False
    if _is_health_intent(text) or _is_open_intent(text):
        return False
    if _FILE_REQUEST_RE.search(text):
        return False
    if re.search(
        r"\b(?:hello|hi|hey|thanks|thank\s+you|good\s+(?:morning|afternoon|evening|night)|"
        r"what\s+can\s+you\s+do|who\s+are\s+you|tell\s+me\s+a\s+joke|"
        r"let'?s\s+(?:chat|talk)|what\s+do\s+you\s+think|"
        r"how\s+was\s+your\s+(?:day|night))\b",
        text,
        re.IGNORECASE,
    ):
        return True
    if _CASUAL_CHAT_RE.search(text) and not _FACTUAL_LOOKUP_RE.search(text):
        return True
    if _is_fileish_intent(text):
        return False
    # Proper nouns / org names (Tamman, Vincent, Linux) → search, not chit-chat.
    if _has_named_topic(text):
        return False
    if _INFO_REQUEST_RE.search(text) or _FACTUAL_LOOKUP_RE.search(text):
        return False
    # Short chit-chat without a content interrogative → converse, don't search files.
    words = text.split()
    if len(words) <= 8 and not re.search(
        r"\b(?:who|what|where|when|why|how|summar(?:y|ize)|explain|list|about|"
        r"are\s+there|do\s+you\s+have|any)\b",
        text,
        re.IGNORECASE,
    ):
        return True
    return False


def _plan_is_conversation(plan: Any) -> bool:
    intent = str(getattr(plan, "intent", "") or "")
    return bool(_CONVERSATION_PLAN_RE.search(intent))


def _should_chat_instead_of_search(question: str, plan: Any = None) -> bool:
    if _is_casual_chat_intent(question):
        return True
    if plan is None or not _plan_is_conversation(plan):
        return False
    text = (question or "").strip()
    if not text or _is_health_intent(text) or _is_open_intent(text):
        return False
    if _FILE_REQUEST_RE.search(text) or _FACTUAL_LOOKUP_RE.search(text):
        return False
    return True


def _chat_answer(
    req: AskRequest,
    *,
    assistant_name: str | None,
    identity: str,
    chat_history: str,
) -> AskResponse:
    name = assistant_name or "MarvinOS"
    if _deferring_answer(req):
        return AskResponse(question=req.question, mode=req.mode, answer="", local_intent="chat")
    system = (
        f"You are {name}, a friendly local desktop assistant for MarvinOS. "
        "You can chat casually, and you can also help with local files when asked. "
        "Continue the conversation naturally. React to what the person just said. "
        "You may use facts already established in this conversation. "
        "Do not invent new facts, and do not invent contents of the user's files. "
        "If they ask about files, say you can search them. "
        "Keep answers concise and natural for spoken replies."
    )
    prompt = (
        f"{identity}"
        f"{chat_history}"
        f"User: {req.question}\n"
        f"{name}:"
    )
    answer = ollama.generate(
        _answer_model_for(req),
        prompt,
        system=system,
        options={"temperature": 0.6, "num_predict": 512},
    ).strip()
    if not answer:
        answer = f"I'm here. What would you like to talk about?"
    return AskResponse(
        question=req.question,
        mode=req.mode,
        answer=answer,
        local_intent="chat",
    )


def _open_search_query(question: str, assistant_name: str | None = None) -> str:
    text = _strip_assistant_name(question, assistant_name) or (question or "")
    text = _OPEN_INTENT_RE.sub(" ", text)
    text = _OPEN_QUERY_NOISE_RE.sub(" ", text)
    text = re.sub(r"[?!.]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or "file"


def _hit_recency_key(hit: SearchHit) -> tuple:
    """Newer documents sort higher.

    Age is the later of filesystem modified time, document_date, and the latest
    concrete year/date in the file body. ``Present`` in a role range is ignored
    so an end-dated revision outranks a stale ``…–Present`` copy.
    """
    from marvinos_common.yaml_doc import freshness_stamp

    stamp = freshness_stamp(
        hit.document_date,
        hit.modified_time,
        _hit_content_blob(hit),
    )
    return (stamp,)


def _recency_lower_better(hit: SearchHit) -> float:
    """Ascending sort key: newer docs get smaller (more negative) values."""
    best = (_hit_recency_key(hit)[0] or "")
    m = re.match(
        r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})",
        best,
    )
    if not m:
        return 0.0
    y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
    # Compact numeric timestamp; negate so newer sorts first when lower=better.
    return -(y * 1_000_000_000 + mo * 1_000_000 + d * 10_000 + hh * 100 + mm + ss / 100.0)


def _sort_hits_newest_first(hits: list[SearchHit]) -> list[SearchHit]:
    return sorted(hits, key=_hit_recency_key, reverse=True)


def _is_media_hit(hit: SearchHit) -> bool:
    mime = (hit.mime_type or "").lower()
    ctype = (hit.content_type or "").lower()
    name = (hit.filename or Path(hit.path).name).lower()
    if ctype in {"image", "audio", "video"}:
        return True
    if mime.startswith(("image/", "audio/", "video/")):
        return True
    return name.endswith(
        (
            ".mp3",
            ".wav",
            ".flac",
            ".ogg",
            ".m4a",
            ".aac",
            ".mp4",
            ".mkv",
            ".webm",
            ".mov",
            ".avi",
            ".jpg",
            ".jpeg",
            ".png",
            ".gif",
            ".webp",
            ".pdf",
        )
    )


def _pick_open_hit(hits: list[SearchHit], query: str) -> SearchHit | None:
    if not hits:
        return None
    media_types = _media_content_types_for_query(query)
    pool = _filter_hits_by_media_types(hits, media_types)
    tokens = [t for t in re.split(r"[^a-z0-9]+", query.lower()) if len(t) >= 2]
    ranked: list[tuple[float, str, SearchHit]] = []
    for hit in pool:
        name = (hit.filename or Path(hit.path).name).lower()
        path_l = (hit.path or "").lower()
        score = float(hit.relevance_score or hit.rag_score or hit.fts_score or 0.0)
        for token in tokens:
            if token in name:
                score += 8.0
            elif token in path_l:
                score += 3.0
        if any(t in {"resume", "cv"} for t in tokens) and any(
            tip in name for tip in ("resume", "cv", "curriculum")
        ):
            score += 12.0
        if media_types and _hit_matches_content_types(hit, media_types):
            score += 10.0
        elif any(t in {"photo", "picture", "image"} for t in tokens) and (
            (hit.content_type or "").lower() == "image"
            or (hit.mime_type or "").lower().startswith("image/")
        ):
            score += 6.0
        elif any(t in {"video", "movie", "clip"} for t in tokens) and (
            (hit.content_type or "").lower() == "video"
            or (hit.mime_type or "").lower().startswith("video/")
        ):
            score += 6.0
        elif any(t in {"music", "song", "audio", "track"} for t in tokens) and (
            (hit.content_type or "").lower() == "audio"
            or (hit.mime_type or "").lower().startswith("audio/")
        ):
            score += 6.0
        ranked.append((score, _hit_recency_key(hit), hit))
    ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return ranked[0][2]


def _format_health_answer(load: dict[str, Any], api_health: dict[str, Any], idx: dict[str, Any]) -> str:
    bits: list[str] = []
    cpu = load.get("cpu_percent")
    load1 = load.get("load1")
    if cpu is not None:
        bits.append(f"CPU at {float(cpu):.0f}%")
    elif load1 is not None:
        bits.append(f"load average {float(load1):.2f}")
    if load.get("ram_used_gib") is not None and load.get("ram_total_gib") is not None:
        bits.append(
            f"RAM {float(load['ram_used_gib']):.1f} of {float(load['ram_total_gib']):.1f} GiB"
        )
    gpu = load.get("gpu") or {}
    if gpu.get("available"):
        util = gpu.get("util_percent")
        name = gpu.get("name") or gpu.get("model") or "GPU"
        if util is not None:
            bits.append(f"{name} at {float(util):.0f}%")
        else:
            bits.append(str(name))
        if gpu.get("mem_used_mib") is not None and gpu.get("mem_total_mib") is not None:
            bits.append(
                f"VRAM {float(gpu['mem_used_mib']) / 1024:.1f}/"
                f"{float(gpu['mem_total_mib']) / 1024:.1f} GiB"
            )
    elif load.get("error"):
        bits.append("host metrics temporarily unavailable")

    ollama_ok = bool(api_health.get("ollama"))
    waiting = int(idx.get("files_waiting") or 0)
    total = int(idx.get("total_files") or 0)
    service = "Ollama is up" if ollama_ok else "Ollama looks down"
    qd = idx.get("qdrant") if isinstance(idx.get("qdrant"), dict) else {}
    qd_state = str(qd.get("state") or api_health.get("qdrant_state") or "")
    if qd_state == "ready" or api_health.get("qdrant"):
        points = qd.get("points_count")
        qdrant_bit = (
            f"Qdrant is ready with {int(points):,} points"
            if points is not None
            else "Qdrant is ready"
        )
    elif qd_state == "recovering":
        recover = qd.get("recover") or {}
        if recover.get("current") is not None and recover.get("total"):
            qdrant_bit = (
                f"Qdrant is recovering "
                f"{int(recover['current']):,}/{int(recover['total']):,} vectors"
            )
        else:
            qdrant_bit = "Qdrant is recovering its vector collection"
    elif qd_state:
        qdrant_bit = f"Qdrant is {qd_state}"
    else:
        qdrant_bit = "Qdrant status unknown"
    index_bit = (
        f"index has {total} files with {waiting} still waiting"
        if total
        else "index stats unavailable"
    )
    feeling = "I'm doing well"
    if (cpu is not None and float(cpu) >= 85) or (load1 is not None and float(load1) >= 8):
        feeling = "I'm a bit busy"
    elif qd_state == "recovering":
        feeling = "I'm okay — RAG is paused while Qdrant finishes loading"
    elif not ollama_ok or load.get("error"):
        feeling = "I'm okay, with a couple of rough edges"
    body = "; ".join(bits) if bits else "host metrics unavailable"
    return f"{feeling}. {body}. {service}, {qdrant_bit}, and the {index_bit}."


def _agent_open_host_path(host_path: str) -> dict[str, Any]:
    with httpx.Client(timeout=10.0) as client:
        resp = client.post(
            f"{settings.desktop_agent_url.rstrip('/')}/open",
            json={"path": host_path},
            headers=_desktop_agent_headers(),
        )
        try:
            body = resp.json()
        except Exception:
            body = {}
        if resp.status_code >= 400:
            detail = body.get("detail") or body.get("status") or f"desktop agent HTTP {resp.status_code}"
            raise HTTPException(status_code=502, detail=detail)
        return {
            "status": "opened",
            "path": host_path,
            "agent_status": resp.status_code,
            "agent": body,
        }


def _try_local_ask_intent(
    req: AskRequest,
    *,
    question_for_retrieval: str,
    assistant_name: str | None,
) -> AskResponse | None:
    """Handle health checks and open/play/show file requests without RAG."""
    q = (req.question or "").strip()
    if not q:
        return None

    if _is_health_intent(question_for_retrieval) or _is_health_intent(q):
        load = system_load()
        api_health = health()
        idx = status()
        answer = _format_health_answer(load, api_health, idx)
        return AskResponse(
            question=req.question,
            mode=req.mode,
            answer=answer,
            local_intent="health",
        )

    if not (_is_open_intent(question_for_retrieval) or _is_open_intent(q)):
        return None

    search_q = _open_search_query(question_for_retrieval or q, assistant_name)
    search_result = _run_search(
        q=search_q,
        mode=req.mode if req.mode in ("filesystem", "rag", "both") else "both",
        limit=max(req.limit, 64),
        rank=True,
        build_context=False,
        force_rank=True,
        rank_query=search_q,
        semantic_q=search_q,
        scope=req.scope,
        restrict_path=_normalize_restrict_path(req.restrict_path),
    )
    hit = _pick_open_hit(list(search_result.results or []), search_q)
    if hit is None:
        return AskResponse(
            question=req.question,
            mode=req.mode,
            answer=f'I searched for “{search_q}” but could not find a matching file to open.',
            results=list(search_result.results or []),
            local_intent="open",
        )

    hit.selected = True
    host_path = to_host_path(hit.path)
    try:
        _agent_open_host_path(host_path)
    except HTTPException as exc:
        return AskResponse(
            question=req.question,
            mode=req.mode,
            answer=f"I found {(hit.filename or Path(hit.path).name)}, but could not open it: {exc.detail}",
            selected_paths=[hit.path],
            results=[hit],
            local_intent="open",
            opened_path=None,
        )

    name = hit.filename or Path(hit.path).name
    if _is_media_hit(hit):
        verb = "Playing" if (hit.mime_type or "").lower().startswith(("audio/", "video/")) else "Opening"
        answer = f"{verb} {name} with the default app."
    else:
        answer = f"Opening {name} with the default app."
    return AskResponse(
        question=req.question,
        mode=req.mode,
        answer=answer,
        selected_paths=[hit.path],
        results=[hit],
        local_intent="open",
        opened_path=host_path,
    )


def _format_chat_history(history: list[AskHistoryTurn]) -> str:
    if not history:
        return ""
    lines = ["Prior conversation:"]
    for turn in history[-8:]:
        role = "User" if turn.role == "user" else "Assistant"
        lines.append(f"{role}: {turn.content.strip()}")
    return "\n".join(lines) + "\n"


def _hits_for_paths(paths: list[str]) -> list[SearchHit]:
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for path in paths:
        if not path or path in seen:
            continue
        seen.add(path)
        rec = repo.get_by_path(path)
        if not rec:
            hits.append(
                SearchHit(
                    path=path,
                    filename=Path(path).name,
                    sources=["reuse"],
                    selected=True,
                )
            )
            continue
        hit = _hit_from_record(rec, sources=["reuse"])
        hit.selected = True
        hits.append(hit)
    return hits


def _deep_excerpt(text: str, tokens: list[str], budget: int) -> str:
    """Keep the passages of a document that best match the question."""
    text = text.strip()
    if len(text) <= budget:
        return text
    size = min(1_200, max(400, budget // 2))
    chunks = [text[i : i + size] for i in range(0, len(text), size)]
    words = [t.lower() for t in tokens if len(t) >= 3]

    def score(i: int) -> tuple[int, int]:
        low = chunks[i].lower()
        return (-sum(low.count(w) for w in words), i)

    keep = max(1, budget // size)
    picked = sorted(sorted(range(len(chunks)), key=score)[:keep])
    return "\n…\n".join(chunks[i].strip() for i in picked)[:budget]


def _deep_ask_context(question: str, search_result: SearchResponse, context: str, budget: int) -> str:
    """Add document text and summaries so the large model sees more of each source."""
    room = budget - len(context)
    if room < 1_000:
        return context[:budget]
    by_path = {h.path: h for h in search_result.results}
    hits = [
        by_path[p]
        for p in (search_result.selected_paths or [])
        if p in by_path and not str(p).startswith(("http://", "https://"))
    ]
    if not hits:
        return context
    hits.sort(key=lambda h: float(h.rag_score or 0.0), reverse=True)
    from marvinos_common.yaml_doc import strip_fact_card_chunks

    tokens = list(_subject_tokens(question)) + list(_facet_tokens(question))
    per_doc = max(1_200, min(12_000, room // len(hits) - 200))
    bits: list[str] = []
    for hit in hits:
        if room < 500:
            break
        body = ""
        rec = None
        if hit.id is not None and not hit.host_id:
            try:
                rec = repo.get_by_id(hit.id)
            except Exception:
                rec = None
        if rec is not None and rec.path == hit.path and _principal_may_read(rec.path):
            body = (getattr(rec, "extracted_text", None) or "").strip()
        if not body:
            body = strip_fact_card_chunks((hit.fact_card or hit.summary or "").strip(), max_chars=per_doc)
        if not body:
            continue
        excerpt = _deep_excerpt(body, tokens, min(per_doc, room - 200))
        block = f"### Source: {hit.filename}\nPath: {hit.path}\nDocument text:\n{excerpt}"
        bits.append(block)
        room -= len(block) + 2
    if not bits:
        return context
    extra = "\n\n".join(bits)
    return (f"{context}\n\n{extra}" if context else extra)[:budget]


def _office_file_text(path: str) -> str:
    """Indexed text of one file the caller may read."""
    rec = repo.get_by_path(path)
    if rec is None or not _principal_may_read(rec.path):
        return ""
    return str(getattr(rec, "extracted_text", None) or "")


def _build_ask_context(question: str, search_result: SearchResponse, *, deep: bool = False) -> str:
    context = (search_result.context or "").strip()
    if context:
        return context

    # Prefer selected paths; fall back to top results and sync selection.
    selected = list(search_result.selected_paths or [])
    by_path = {h.path: h for h in search_result.results}
    hits = [by_path[p] for p in selected if p in by_path]
    if not hits:
        hits = list(search_result.results[:8])
        search_result.selected_paths = [h.path for h in hits]
        for h in hits:
            h.selected = True
    # Newer documents first — then cap. Truncating before the sort used to keep
    # stale named resumes and drop the freshest Documents CV.
    hits = _sort_hits_newest_first(hits)[: _DEEP_SOURCES if deep else 10]
    search_result.selected_paths = [h.path for h in hits]

    # Prefer attributed lines (with resume location synthesis) over raw card dumps.
    from marvinos_common.yaml_doc import select_attributed_lines, strip_fact_card_chunks

    bits = []
    budget = _DEEP_CONTEXT_CHARS // 2 if deep else 24_000
    used = 0
    subject = _subject_tokens(question)
    for hit in hits:
        raw_body = (hit.fact_card or hit.summary or "").strip()
        lines, yaml_rows = select_attributed_lines(
            raw_body,
            question,
            subject_tokens=subject,
            max_lines=200,
            max_chars=max(2_500, budget - used),
            filename=hit.filename,
            path=hit.path,
        )
        if not yaml_rows:
            # Subject was asked but this card has nothing about them — omit
            # non-media docs (don't dump Helms because keywords mention Vincent).
            # Media/vision cards still contribute summary/tags as context.
            # Filename/path entity hits still get a stub (existence asks like
            # "are there invoices for Tamman?" need the selected filenames).
            entity_blob = f"{hit.filename or ''} {hit.path or ''}".lower()
            entity_name_hit = any(
                len(t) >= 4 and t not in _INTENT_WORDS and t in entity_blob
                for t in subject
            )
            if subject and not _is_media_hit(hit) and not entity_name_hit:
                continue
            # Prefer the full card body for diagnosis (chunks still stripped).
            body = (
                strip_fact_card_chunks(raw_body, max_chars=max(8_000, budget - used))
                if raw_body
                else ""
            )
            if not body:
                tags = ""
                if isinstance(hit.tags, list) and hit.tags:
                    tags = "tags: " + ", ".join(str(t) for t in hit.tags[:24])
                body = hit.summary or tags or hit.filename or "(none)"
            line_note = ""
        else:
            body = "\n".join(yaml_rows)
            line_note = f"Attributed lines: {len(yaml_rows)}\n\n"
        block = (
            f"### Source: {hit.filename}\n"
            f"Path: {hit.path}\n"
            f"Modified: {hit.modified_time or 'unknown'}\n"
            f"Document revision/date (file metadata — not a life event): {hit.document_date or 'unknown'}\n"
            f"{line_note}"
            f"```yaml\n{body}\n```"
        )
        if used and used + len(block) + 2 > budget:
            break
        bits.append(block)
        used += len(block) + 2
    if bits:
        return "\n\n".join(bits)

    paths = search_result.selected_paths or [h.path for h in search_result.results[:3]]
    if not paths:
        return ""
    try:
        with httpx.Client(timeout=120.0) as client:
            resp = client.post(
                f"{settings.context_builder_url.rstrip('/')}/build",
                json={
                    "user_query": question,
                    "paths": paths,
                    "max_chars": budget,
                    "include_excerpts": False,
                    "select_yaml_parts": True,
                    "lines_only": True,
                    "subject_tokens": _subject_tokens(question),
                    "max_lines_per_doc": 40,
                },
            )
            if resp.status_code == 200:
                return str(resp.json().get("assembled_context") or "").strip()
    except Exception as exc:
        log.info(f"ask context builder unavailable err={exc}")
    return ""


def _host_diagnosis_events(req: AskRequest) -> Iterator[dict[str, Any]]:
    """Answer from a redacted host bundle. Does not retrieve indexed files."""
    from marvinos_common.diagnose import bundle_as_context, gather_bundle
    from marvinos_common.prompts import PromptLoader

    yield {"type": "status", "step": "context", "label": "Collecting host context…"}
    unit = (req.diagnose_unit or "").strip() or None
    bundle = gather_bundle(unit=unit)
    context = bundle_as_context(bundle)
    prompts = PromptLoader(settings.prompts_dir)
    try:
        prompt, _version = prompts.render(
            "diagnose.txt",
            user_query=req.question,
            assembled_context=context,
            chat_history="",
            assistant_identity="",
        )
    except FileNotFoundError:
        prompt = (
            "Explain this host failure from the context only.\n\n"
            f"Question: {req.question}\n\nContext:\n{context}\n"
        )
    model = _answer_model_for(req)
    answer = ""
    model_ok = False
    try:
        if ollama.healthy():
            yield {"type": "status", "step": "answer", "label": "Generating diagnosis…"}
            answer = ollama.generate(
                model,
                prompt,
                options={"temperature": 0.2, "num_predict": 768},
            ).strip()
            model_ok = bool(answer)
    except Exception as exc:  # noqa: BLE001
        log.info(f"host diagnosis model unavailable err={exc}")
    if not model_ok:
        answer = (
            "Chat cannot answer yet because the diagnosis model is unavailable. "
            "Here is the gathered host context:\n\n" + context
        )
    result = AskResponse(
        question=req.question,
        mode="host-diagnosis",
        answer=answer,
        assembled_context=context,
        context_chars=len(context),
        local_intent="host-diagnosis",
        grounded=True,
        answer_model=model if model_ok else None,
    )
    yield {"type": "result", "data": result.model_dump()}


def _ask_events(req: AskRequest) -> Iterator[dict[str, Any]]:
    """Yield NDJSON-ready Ask progress events, ending with result or error."""
    from marvinos_common.ask_retrieval_plan import plan_ask_retrieval, plan_from_mapping
    from marvinos_common.db import _fts_tokens
    from marvinos_common.prompts import PromptLoader

    prompts = PromptLoader(settings.prompts_dir)
    defer = _deferring_answer(req)
    chosen_model = getattr(req, "_answer_model", "")
    req = _rewrite_narrow_followup(_rewrite_search_choice(req))
    if defer:
        req._defer_answer = True
    if chosen_model:
        req._answer_model = chosen_model
    assistant_name = (req.assistant_name or "").strip() or None
    if req.mode == "host-diagnosis":
        yield from _host_diagnosis_events(req)
        return
    name_tokens = _assistant_name_tokens(assistant_name)
    question_for_retrieval = _strip_assistant_name(req.question, assistant_name) or req.question
    # Spoken spelling like T-A-M-M-A-N → TAMMAN before token/plan extraction.
    try:
        from marvinos_common.ask_retrieval_plan import collapse_spelled_letters

        question_for_retrieval = collapse_spelled_letters(question_for_retrieval)
    except Exception:
        pass
    fts_tokens = [
        t
        for t in _fts_tokens(question_for_retrieval)
        if t not in _PRONOUN_WORDS and t not in _INTENT_WORDS and t not in name_tokens
    ]
    # Person/entity names only — facets like health/professional stay out of the
    # vector/FTS query so we search "john vincent", not "john vincent health".
    entity = [
        t
        for t in _entity_tokens(question_for_retrieval)
        if t not in name_tokens
    ]
    subject = [
        t
        for t in _effective_subject_tokens(question_for_retrieval, req.history)
        if t not in name_tokens
    ]
    hist_subj = [
        t for t in _subjects_from_history(req.history) if t not in name_tokens
    ]
    # Prefer a stable multi-token person name for retrieval.
    if len(entity) >= 2:
        retrieval_query = " ".join(entity)
    elif len(hist_subj) >= 2:
        retrieval_query = " ".join(hist_subj)
    elif entity and hist_subj:
        # "John's experience" + prior "John Vincent" → search the full name.
        merged: list[str] = []
        for t in list(entity) + list(hist_subj):
            if t not in merged:
                merged.append(t)
        retrieval_query = " ".join(merged)
    elif entity:
        retrieval_query = " ".join(entity)
    elif subject:
        retrieval_query = " ".join(_entity_tokens(" ".join(subject)) or subject)
    elif fts_tokens:
        retrieval_query = " ".join(fts_tokens)
    else:
        retrieval_query = (
            " ".join(hist_subj) if hist_subj else question_for_retrieval.strip()
        )
    prefer_doc_classes: list[str] = []
    semantic_query = question_for_retrieval
    retrieval_plan = None

    if assistant_name:
        identity = (
            f'Your spoken name is "{assistant_name}". '
            "When the user includes that name in a question (at the start or end), "
            "they are addressing you — treat it as a vocative, not as a person, "
            "filename, or search topic unless the source context clearly says otherwise.\n"
        )
    else:
        identity = ""
    speaker_name = (req.speaker_name or "").strip() or None
    if speaker_name:
        identity += (
            f'The person speaking is "{speaker_name}". '
            "Use that name only when a greeting or a direct address would sound natural. "
            "Do not begin every reply with their name. "
            "Do not treat their name as a file-search topic unless they ask about a person with that name.\n"
        )

    # Local intents: health/"how are you" and open/show/play file requests.
    local = _try_local_ask_intent(
        req,
        question_for_retrieval=question_for_retrieval,
        assistant_name=assistant_name,
    )
    if local is not None:
        yield {
            "type": "status",
            "step": "answer",
            "label": (
                "Checking system health…"
                if local.local_intent == "health"
                else "Opening matching file…"
            ),
        }
        yield {"type": "result", "data": local.model_dump()}
        return

    chat_history = _format_chat_history(req.history)
    if _is_casual_chat_intent(question_for_retrieval) or _is_casual_chat_intent(req.question):
        yield {"type": "status", "step": "answer", "label": "Chatting…"}
        chat = _chat_answer(
            req,
            assistant_name=assistant_name,
            identity=identity,
            chat_history=chat_history,
        )
        yield {"type": "result", "data": chat.model_dump()}
        return

    # Pre-RAG plan: the model decides what file *content* would answer this.
    yield {
        "type": "status",
        "step": "plan",
        "label": "Planning retrieval…",
    }
    prepared = plan_from_mapping(req.retrieval_plan)
    if prepared is not None:
        retrieval_plan = prepared
    else:
        try:
            plan_prompt, _plan_ver = prompts.render(
                "retrieval_plan.txt",
                user_query=question_for_retrieval,
            )
        except FileNotFoundError:
            plan_prompt = ""
        retrieval_plan = plan_ask_retrieval(
            question_for_retrieval,
            history_subjects=hist_subj,
            llm_generate=ollama.generate if plan_prompt else None,
            model=settings.ranking_model if plan_prompt else None,
            prompt_text=plan_prompt or None,
        )
    if retrieval_plan.search_keywords.strip():
        retrieval_query = retrieval_plan.search_keywords.strip()
    prefer_doc_classes = list(retrieval_plan.prefer_doc_classes or [])
    if not prefer_doc_classes and _career_topic_query(question_for_retrieval):
        prefer_doc_classes = ["resume"]
    semantic_query = (
        retrieval_plan.semantic_query.strip()
        or question_for_retrieval
    )
    if retrieval_plan.subject_tokens:
        from marvinos_common.ask_retrieval_plan import flatten_subject_tokens

        subject = [
            t
            for t in flatten_subject_tokens(retrieval_plan.subject_tokens)
            if t not in name_tokens
            and t not in _INTENT_WORDS
            and t not in _PRONOUN_WORDS
        ] or subject
    yield {
        "type": "status",
        "step": "plan",
        "label": (
            "Need a clearer question…"
            if retrieval_plan.needs_clarification
            else f"Retrieval plan: {retrieval_plan.intent}"
        ),
        "retrieval_plan": retrieval_plan.as_status(),
        "retrieval_query": retrieval_query,
        "prefer_doc_classes": prefer_doc_classes,
    }

    if _should_chat_instead_of_search(question_for_retrieval, retrieval_plan) or _should_chat_instead_of_search(
        req.question, retrieval_plan
    ):
        yield {"type": "status", "step": "answer", "label": "Chatting…"}
        chat = _chat_answer(
            req,
            assistant_name=assistant_name,
            identity=identity,
            chat_history=chat_history,
        )
        yield {"type": "result", "data": chat.model_dump()}
        return

    # Model could not tell what information to retrieve — ask instead of guessing.
    if req.mode == "auto":
        from marvinos_common.ask_retrieval_plan import WEB_RAG_CLARIFY

        retrieval_plan = _plan_search_target(question_for_retrieval, retrieval_plan)
        if retrieval_plan.search_target_unsure:
            retrieval_plan.needs_clarification = True
            retrieval_plan.clarify_question = WEB_RAG_CLARIFY
    elif req.mode == "web":
        retrieval_plan.search_target = "web"
        retrieval_plan.search_target_unsure = False
    elif req.mode == "rag-web":
        retrieval_plan.search_target = "both"
        retrieval_plan.search_target_unsure = False
    req.mode = _resolve_auto_mode(req.mode, retrieval_plan)

    if defer and retrieval_plan.needs_clarification and retrieval_plan.clarify_question.strip():
        chat = _chat_answer(req, assistant_name=assistant_name, identity=identity, chat_history=chat_history)
        yield {"type": "result", "data": chat.model_dump()}
        return
    if retrieval_plan.needs_clarification and retrieval_plan.clarify_question.strip():
        clarify = retrieval_plan.clarify_question.strip()
        yield {
            "type": "status",
            "step": "answer",
            "label": "Asking a follow-up…",
        }
        result = AskResponse(
            question=req.question,
            mode=req.mode,
            answer=clarify,
            selected_paths=[],
            results=[],
            context_chars=0,
            assembled_context="",
            reused_sources=False,
            reused_context=False,
            local_intent="clarify",
            grounded=True,
            retrieval_query=None,
            question_for_retrieval=question_for_retrieval,
            fts_tokens=list(fts_tokens),
            subject_tokens=list(subject),
            retrieval_plan=retrieval_plan.as_status(),
            prefer_doc_classes=[],
            search_again=bool(req.search_again),
            scope=getattr(req, "scope", None) or "local",
            answer_model=settings.ranking_model.strip() or settings.summary_model,
        )
        yield {"type": "result", "data": result.model_dump()}
        return

    reuse_paths = [p for p in (req.reuse_paths or []) if p]
    restrict_path = _normalize_restrict_path(req.restrict_path)
    if restrict_path:
        directory = _restrict_is_directory(restrict_path)
        reuse_paths = [
            path
            for path in reuse_paths
            if _path_in_restrict_scope(path, restrict_path, directory=directory)
        ]
    sticky_context = (req.reuse_context or "").strip()
    if restrict_path and sticky_context and not reuse_paths:
        sticky_context = ""
    sticky_covers = (
        bool(sticky_context)
        and _context_covers_question(sticky_context, question_for_retrieval)
    )
    # Sticky assembled context wins until clear / Search again / uncovered facet.
    use_sticky_context = bool(sticky_context) and not req.search_again and sticky_covers
    reused = bool(reuse_paths) and not req.search_again
    if (
        sticky_context
        and not req.search_again
        and not sticky_covers
    ):
        # Kept window lacks this question's facets (e.g. ethics after a bio ask) —
        # force a fresh RAG/filesystem search instead of re-reading the same dump.
        reused = False
        reuse_paths = []
        use_sticky_context = False
    elif (
        reused
        and not use_sticky_context
        and not _paths_cover_subject(reuse_paths, question_for_retrieval, req.history)
    ):
        # Prior sources don't cover this question's subject — search again.
        reused = False
        reuse_paths = []
    # Pronoun / empty-subject follow-ups with history must keep prior sources when
    # available (unless the user explicitly asked to search again).
    if (
        not req.search_again
        and reuse_paths
        and req.history
        and not _subject_tokens(question_for_retrieval)
        and not _facet_tokens(question_for_retrieval)
    ):
        reused = True
    if use_sticky_context:
        reused = True
    if req.mode == "web":
        reused = False
        use_sticky_context = False
        reuse_paths = []

    try:
        web_hits: list[SearchHit] = []
        web_context = ""
        if _ask_needs_web(req.mode):
            from marvinos_common.ask_retrieval_plan import web_research_query

            web_query = web_research_query(
                question_for_retrieval,
                subject_tokens=list(getattr(retrieval_plan, "subject_tokens", None) or []),
                semantic_query=semantic_query,
            )
            yield {
                "type": "status",
                "step": "search",
                "label": "Searching the web…",
                "mode": req.mode,
                "retrieval_query": web_query,
            }
            try:
                if defer:
                    web_hits, web_context = _web_hits_and_context(web_query, deep=True)
                else:
                    web_hits, web_context = _web_hits_and_context(web_query)
            except HTTPException as exc:
                if req.mode == "web":
                    raise
                log.info(f"web search skipped err={exc.detail}")
                web_hits, web_context = [], ""

        if use_sticky_context:
            yield {
                "type": "status",
                "step": "search",
                "label": "Keeping previous context…",
                "mode": req.mode,
                "reused_sources": True,
                "reused_context": True,
            }
            hits = _hits_for_paths(reuse_paths) if reuse_paths else []
            selected = [h.path for h in hits] if hits else list(reuse_paths)
            for h in hits:
                h.selected = True
            search_result = SearchResponse(
                query=req.question,
                mode=req.mode,
                results=hits,
                selected_paths=selected,
                context=sticky_context,
            )
            yield {
                "type": "status",
                "step": "select",
                "label": "Using prior sources…",
                "sources": len(selected),
                "hits": len(hits),
                "reused_sources": True,
                "reused_context": True,
            }
        elif reused:
            yield {
                "type": "status",
                "step": "search",
                "label": "Reusing previous sources…",
                "mode": req.mode,
                "reused_sources": True,
            }
            hits = _hits_for_paths(reuse_paths)
            selected = [h.path for h in hits]
            for h in hits:
                h.selected = True
            search_result = SearchResponse(
                query=req.question,
                mode=req.mode,
                results=hits,
                selected_paths=selected,
            )
            yield {
                "type": "status",
                "step": "select",
                "label": "Using prior sources…",
                "sources": len(selected),
                "hits": len(hits),
                "reused_sources": True,
            }
        elif req.mode == "web":
            selected = [hit.path for hit in web_hits]
            search_result = SearchResponse(
                query=req.question,
                mode=req.mode,
                results=web_hits,
                selected_paths=selected,
                context=web_context,
            )
            yield {
                "type": "status",
                "step": "select",
                "label": "Selecting web sources…",
                "sources": len(selected),
                "hits": len(web_hits),
            }
        else:
            yield {
                "type": "status",
                "step": "search",
                "label": "Searching files…",
                "mode": req.mode,
                "retrieval_query": retrieval_query,
                "question_for_retrieval": question_for_retrieval,
                "fts_tokens": list(fts_tokens),
                "subject_tokens": list(subject),
                "scope": req.scope,
            }
            search_result = _run_search(
                q=retrieval_query,
                mode=_file_search_mode(req.mode),
                # Expansive FTS+RAG pool; pairwise bubble sort ranks the head.
                limit=max(req.limit, 128 if defer else 64),
                deep=defer,
                rank=True,
                build_context=False,
                force_rank=True,
                # Rank against the natural question; embed with the guided semantic query.
                rank_query=question_for_retrieval,
                semantic_q=semantic_query,
                scope=req.scope,
                prefer_doc_classes=prefer_doc_classes,
                restrict_path=_normalize_restrict_path(req.restrict_path),
            )
            selected = list(search_result.selected_paths or [])
            if not selected and search_result.results:
                selected = [c.path for c in search_result.results[:3]]
                for c in search_result.results[:3]:
                    c.selected = True
                search_result.selected_paths = selected
            yield {
                "type": "status",
                "step": "select",
                "label": "Selecting sources…",
                "sources": len(selected),
                "hits": len(search_result.results),
            }
            if not defer and _search_needs_narrowing(search_result):
                count = int(search_result.match_count or search_result.candidate_count or 0)
                clarify = _narrow_search_question(
                    question_for_retrieval,
                    list(search_result.results or []),
                    count,
                )
                yield {
                    "type": "status",
                    "step": "answer",
                    "label": "Asking a follow-up…",
                }
                result = _clarify_ask_response(
                    req,
                    question_for_retrieval=question_for_retrieval,
                    clarify=clarify,
                    retrieval_plan=retrieval_plan,
                    fts_tokens=list(fts_tokens),
                    subject=list(subject),
                )
                yield {"type": "result", "data": result.model_dump()}
                return

        context_cap = _DEEP_CONTEXT_CHARS if defer else 24_000
        if use_sticky_context:
            context = sticky_context[:context_cap]
            selected = list(search_result.selected_paths or selected)
            yield {
                "type": "status",
                "step": "context",
                "label": "Reusing context window…",
                "context_chars": len(context),
                "sources": len(selected),
                "reused_context": True,
            }
        else:
            yield {
                "type": "status",
                "step": "context",
                "label": "Assembling context…",
                "sources": len(search_result.selected_paths or []),
            }

            selected = list(search_result.selected_paths or [])
            if selected:
                # Ask context builder with newest selected sources first.
                by_path = {h.path: h for h in search_result.results}
                ordered_hits = _sort_hits_newest_first(
                    [by_path[p] for p in selected if p in by_path]
                )
                selected = [h.path for h in ordered_hits] or selected
                search_result.selected_paths = selected
                file_paths = [
                    path
                    for path in selected
                    if path and not str(path).startswith(("http://", "https://"))
                ]
                try:
                    if not file_paths:
                        raise RuntimeError("no local files to assemble")
                    with httpx.Client(timeout=120.0) as client:
                        resp = client.post(
                            f"{settings.context_builder_url.rstrip('/')}/build",
                            json={
                                "user_query": req.question,
                                "paths": file_paths,
                                "max_chars": context_cap // 2 if defer else 24_000,
                                "include_excerpts": False,
                                "select_yaml_parts": True,
                                "lines_only": True,
                                "subject_tokens": subject,
                                "max_lines_per_doc": 400 if defer else 40,
                            },
                        )
                        if resp.status_code == 200:
                            search_result.context = resp.json().get("assembled_context")
                        else:
                            log.info(
                                f"ask context build http={resp.status_code} body={(resp.text or '')[:200]}"
                            )
                except Exception as exc:
                    log.info(f"ask context build failed err={exc}")

            if defer:
                context = _build_ask_context(req.question, search_result, deep=True)
                if req.mode != "web":
                    file_cap = context_cap * 2 // 3 if web_context else context_cap
                    context = _deep_ask_context(question_for_retrieval or req.question, search_result, context, file_cap)
            else:
                context = _build_ask_context(req.question, search_result)
            if req.mode == "web":
                context = web_context or context
            elif web_context:
                file_budget = (context_cap * 2 // 3 if defer else 12_000) if context else 0
                web_budget = context_cap - min(len(context), file_budget)
                context = "\n\n".join(
                    part
                    for part in (
                        context[:file_budget] if context else "",
                        web_context[:web_budget],
                    )
                    if part
                )
                existing = {hit.path for hit in search_result.results}
                for hit in web_hits:
                    if hit.path not in existing:
                        search_result.results.append(hit)
                selected = list(search_result.selected_paths or selected) + [
                    hit.path for hit in web_hits if hit.path not in set(selected)
                ]
                search_result.selected_paths = selected
            # Hard ceiling — answer model cannot use 100k+ char dumps.
            if len(context) > context_cap:
                context = context[:context_cap]
            selected = list(search_result.selected_paths or selected)
            for h in search_result.results:
                h.selected = h.path in set(selected)
            yield {
                "type": "status",
                "step": "context",
                "label": "Context ready",
                "context_chars": len(context),
                "sources": len(selected),
            }

        try:
            prompt, _version = prompts.render(
                "answer.txt",
                user_query=req.question,
                assembled_context=context or "(no source context found)",
                chat_history=chat_history,
                assistant_identity=identity,
            )
        except FileNotFoundError:
            prompt = (
                f"{identity}"
                "Answer using only the source context below.\n\n"
                f"{chat_history}"
                f"Question: {req.question}\n\n"
                f"Context:\n{context or '(none)'}\n"
            )
        if _ask_needs_web(req.mode):
            prompt = (
                "The source context may include web pages as well as local files. "
                "Ground every factual claim in that context. Cite web sources by title or URL.\n\n"
                + prompt
            )

        if defer:
            from marvinos_common.ask_grounding import ask_citations

            result = AskResponse(
                question=req.question,
                mode=req.mode,
                answer="",
                selected_paths=selected,
                results=search_result.results,
                context_chars=len(context),
                assembled_context=context or "",
                reused_sources=reused,
                reused_context=use_sticky_context,
                citations=ask_citations(selected),
                retrieval_query=retrieval_query,
                question_for_retrieval=question_for_retrieval,
                fts_tokens=list(fts_tokens),
                subject_tokens=list(subject),
                retrieval_plan=retrieval_plan.as_status() if retrieval_plan else None,
                prefer_doc_classes=list(prefer_doc_classes),
                search_again=bool(req.search_again),
                scope=getattr(req, "scope", None) or "local",
            )
            yield {"type": "result", "data": result.model_dump()}
            return

        yield {
            "type": "status",
            "step": "answer",
            "label": "Generating answer…",
            "context_chars": len(context),
        }

        answer = ollama.generate(
            _answer_model_for(req),
            prompt,
            options={
                "temperature": 0.2,
                "num_predict": 768,
                "repeat_penalty": 1.25,
                "presence_penalty": 0.8,
            },
        ).strip()
        if not answer:
            answer = (
                "I could not generate an answer from the web results."
                if req.mode == "web"
                else "I could not generate an answer from the available files."
            )
        from marvinos_common.ask_grounding import (
            ask_citations,
            collapse_repeated_answer,
            verify_ask_grounding,
        )

        answer = collapse_repeated_answer(answer)
        answer, grounded = verify_ask_grounding(
            answer,
            context or "",
            selected_paths=selected,
        )
        citations = ask_citations(selected)

        log.info(
            f"ask retrieval_query={retrieval_query!r} mode={req.mode} "
            f"intent={(retrieval_plan.intent if retrieval_plan else None)!r} "
            f"prefer={prefer_doc_classes!r} "
            f"hits={len(search_result.results)} selected={len(selected)} "
            f"reused={reused} sticky_context={use_sticky_context} grounded={grounded}"
        )
        result = AskResponse(
            question=req.question,
            mode=req.mode,
            answer=answer,
            selected_paths=selected,
            results=search_result.results,
            context_chars=len(context),
            assembled_context=context or "",
            reused_sources=reused,
            reused_context=use_sticky_context,
            citations=citations,
            grounded=grounded,
            retrieval_query=retrieval_query,
            question_for_retrieval=question_for_retrieval,
            fts_tokens=list(fts_tokens),
            subject_tokens=list(subject),
            retrieval_plan=retrieval_plan.as_status() if retrieval_plan else None,
            prefer_doc_classes=list(prefer_doc_classes),
            search_again=bool(req.search_again),
            scope=getattr(req, "scope", None) or "local",
            answer_model=_answer_model_for(req),
        )
        yield {"type": "result", "data": result.model_dump()}
    except HTTPException as exc:
        yield {"type": "error", "detail": str(exc.detail)}
    except Exception as exc:
        log.info(f"ask failed err={exc}")
        yield {"type": "error", "detail": str(exc)}


def _run_ask(
    req: AskRequest,
    *,
    on_step: AskStepCallback | None = None,
) -> AskResponse:
    """Search → select → context → grounded LLM answer, with optional step hooks."""
    result: AskResponse | None = None
    for evt in _ask_events(req):
        if on_step and evt.get("type") == "status":
            on_step(evt)
        if evt.get("type") == "result":
            result = AskResponse(**evt["data"])
        elif evt.get("type") == "error":
            raise HTTPException(status_code=502, detail=evt.get("detail") or "ask failed")
    if result is None:
        raise HTTPException(status_code=502, detail="ask produced no result")
    return result


_FILE_SEARCH_MODES = {"filesystem", "rag", "both"}
_WEB_ASK_MODES = {"web", "rag-web"}


def _history_role_content(item: Any) -> tuple[str, str]:
    if hasattr(item, "role"):
        return str(item.role or ""), str(item.content or "")
    if isinstance(item, dict):
        return str(item.get("role") or ""), str(item.get("content") or "")
    return "", ""


def _rewrite_search_choice(req: AskRequest) -> AskRequest:
    from marvinos_common.ask_retrieval_plan import is_search_choice_clarify, parse_search_choice

    history = list(req.history or [])
    if len(history) < 2:
        return req
    prev_role, prev_question = _history_role_content(history[-2])
    last_role, last_answer = _history_role_content(history[-1])
    if prev_role != "user" or last_role != "assistant":
        return req
    if not is_search_choice_clarify(last_answer):
        return req
    choice = parse_search_choice(req.question)
    if not choice or not prev_question.strip():
        return req
    mode = {"web": "web", "rag": "both", "both": "rag-web"}[choice]
    payload = req.model_dump()
    payload["question"] = prev_question.strip()
    payload["mode"] = mode
    payload["history"] = [
        item.model_dump() if hasattr(item, "model_dump") else item for item in history[:-2]
    ]
    payload["retrieval_plan"] = None
    return AskRequest(**payload)


_NEW_ASK_RE = re.compile(
    r"^\s*(?:hey[, ]+)?(?:can you|could you|please|tell me|search|find|"
    r"show me|open|what|where|who|when|why|how)\b",
    re.IGNORECASE,
)


def _assistant_asked_followup(text: str) -> bool:
    from marvinos_common.ask_retrieval_plan import is_search_choice_clarify

    spoken = (text or "").strip()
    if not spoken:
        return False
    if is_search_choice_clarify(spoken):
        return True
    lowered = spoken.lower()
    if "narrow it down" in lowered or "narrow down" in lowered:
        return True
    return spoken.endswith("?")


def _rewrite_narrow_followup(req: AskRequest) -> AskRequest:
    """Turn a narrowing answer back into a search of the original question."""
    history = list(req.history or [])
    if len(history) < 2:
        return req
    prev_role, prev_question = _history_role_content(history[-2])
    last_role, last_answer = _history_role_content(history[-1])
    if prev_role != "user" or last_role != "assistant":
        return req
    if not _assistant_asked_followup(last_answer) or not prev_question.strip():
        return req
    follow = (req.question or "").strip()
    if not follow or _NEW_ASK_RE.search(follow):
        return req
    payload = req.model_dump()
    payload["question"] = f"{prev_question.strip()} {follow}".strip()
    payload["history"] = [
        item.model_dump() if hasattr(item, "model_dump") else item for item in history[:-2]
    ]
    payload["retrieval_plan"] = None
    payload["search_again"] = True
    if payload.get("mode") in {None, "", "auto", "web"}:
        payload["mode"] = "both"
    return AskRequest(**payload)


def _file_search_mode(mode: str) -> str:
    if mode in _FILE_SEARCH_MODES:
        return mode
    return "both"


def _ask_needs_web(mode: str) -> bool:
    return mode in _WEB_ASK_MODES


def _ask_needs_files(mode: str) -> bool:
    return mode != "web"


def _resolve_auto_mode(mode: str, plan: Any) -> str:
    if mode != "auto":
        return mode
    target = str(getattr(plan, "search_target", "") or "rag")
    if target == "web":
        return "web"
    if target == "both":
        return "rag-web"
    return "both"


def _plan_search_target(question: str, plan: Any) -> Any:
    from marvinos_common.ask_retrieval_plan import heuristic_search_target

    if plan is None:
        return plan
    target, unsure = heuristic_search_target(question)
    planned = str(getattr(plan, "search_target", "") or "rag")
    if getattr(plan, "source", "") == "fallback" or getattr(plan, "search_target_unsure", False):
        plan.search_target = target
        plan.search_target_unsure = unsure
        return plan
    # A confident public-web or file cue wins over a 1.5B plan that guessed the other source.
    if not unsure and target != planned:
        plan.search_target = target
        plan.search_target_unsure = False
        return plan
    # A vague question that the model still sends to files should ask instead of guessing.
    if unsure and planned == "rag":
        plan.search_target_unsure = True
    return plan


def _web_hits_and_context(query: str, *, deep: bool = False) -> tuple[list[SearchHit], str]:
    from web_research import web_page_text, web_research

    data = web_research(query, 6 if deep else 3)
    page_chars = 10_000 if deep else 3500
    pages = {
        str(page.get("url") or ""): page
        for page in (data.get("pages") or [])
        if isinstance(page, dict)
    }
    hits: list[SearchHit] = []
    bits: list[str] = []
    for row in data.get("results") or []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        if not url:
            continue
        page = pages.get(url) or {}
        title = str(page.get("title") or row.get("title") or url).strip() or url
        snippet = str(row.get("snippet") or "").strip()
        body = web_page_text(page, snippet)
        hits.append(
            SearchHit(
                path=url,
                host_path=url,
                filename=title[:180],
                summary=snippet or None,
                snippet=snippet or None,
                sources=["web"],
                selected=True,
            )
        )
        bits.append(f"Web source: {title}\nURL: {url}\n{body[:page_chars]}".strip())
    return hits, "\n\n".join(bits).strip()


def _prepare_ask(req: AskRequest) -> AskPrepareResponse:
    """Understand the request and either acknowledge it or ask a clarifying question.

    This runs before RAG so Chat can speak an intelligent ack, or a question back,
    without starting retrieval.
    """
    from marvinos_common.ask_retrieval_plan import (
        collapse_spelled_letters,
        plan_ask_retrieval,
        spoken_acknowledgment,
    )
    from marvinos_common.prompts import PromptLoader

    req = _rewrite_narrow_followup(_rewrite_search_choice(req))
    assistant_name = (req.assistant_name or "").strip() or None
    question_for_retrieval = _strip_assistant_name(req.question, assistant_name) or req.question
    try:
        question_for_retrieval = collapse_spelled_letters(question_for_retrieval)
    except Exception:
        pass

    if req.mode == "host-diagnosis":
        return AskPrepareResponse(
            action="local",
            question=req.question,
            acknowledgment="I'll look at the host failure, not your files.",
        )

    if _is_health_intent(question_for_retrieval) or _is_health_intent(req.question):
        return AskPrepareResponse(
            action="local",
            question=question_for_retrieval,
            acknowledgment="I'll check how the system is doing.",
        )
    if _is_open_intent(question_for_retrieval) or _is_open_intent(req.question):
        return AskPrepareResponse(
            action="local",
            question=question_for_retrieval,
            acknowledgment="I'll find that file.",
        )
    if _is_casual_chat_intent(question_for_retrieval) or _is_casual_chat_intent(req.question):
        return AskPrepareResponse(
            action="local",
            question=question_for_retrieval,
            acknowledgment="I'll answer that.",
        )

    prompts = PromptLoader(settings.prompts_dir)
    try:
        plan_prompt, _plan_ver = prompts.render(
            "retrieval_plan.txt",
            user_query=question_for_retrieval,
        )
    except FileNotFoundError:
        plan_prompt = ""
    hist_subj = [
        t
        for t in _subjects_from_history(req.history)
        if t not in _assistant_name_tokens(assistant_name)
    ]
    plan = plan_ask_retrieval(
        question_for_retrieval,
        history_subjects=hist_subj,
        llm_generate=ollama.generate if plan_prompt else None,
        model=settings.ranking_model if plan_prompt else None,
        prompt_text=plan_prompt or None,
    )
    if plan.needs_clarification and plan.clarify_question.strip():
        return AskPrepareResponse(
            action="clarify",
            question=question_for_retrieval,
            acknowledgment="",
            clarify_question=plan.clarify_question.strip(),
            retrieval_plan=plan.as_status(),
        )
    if _should_chat_instead_of_search(question_for_retrieval, plan) or _should_chat_instead_of_search(
        req.question, plan
    ):
        return AskPrepareResponse(
            action="local",
            question=question_for_retrieval,
            acknowledgment="I'll answer that.",
            retrieval_plan=plan.as_status(),
        )
    if req.mode == "auto":
        from marvinos_common.ask_retrieval_plan import WEB_RAG_CLARIFY

        plan = _plan_search_target(question_for_retrieval, plan)
        if plan.search_target_unsure:
            plan.needs_clarification = True
            plan.clarify_question = WEB_RAG_CLARIFY
            return AskPrepareResponse(
                action="clarify",
                question=question_for_retrieval,
                acknowledgment="",
                clarify_question=WEB_RAG_CLARIFY,
                retrieval_plan=plan.as_status(),
            )
        req.mode = _resolve_auto_mode(req.mode, plan)
    elif req.mode == "web":
        plan.search_target = "web"
        plan.search_target_unsure = False
    elif req.mode == "rag-web":
        plan.search_target = "both"
        plan.search_target_unsure = False
    else:
        plan.search_target = "rag"
        plan.search_target_unsure = False
    return AskPrepareResponse(
        action="search",
        question=question_for_retrieval,
        acknowledgment=spoken_acknowledgment(question_for_retrieval, plan),
        retrieval_plan=plan.as_status(),
    )


@app.post("/ask/prepare", response_model=AskPrepareResponse)
def ask_prepare(req: AskRequest) -> AskPrepareResponse:
    """Acknowledge or clarify a Chat request before RAG retrieval starts."""
    with _interactive_gpu_hold():
        return _prepare_ask(req)


@app.post("/ask", response_model=AskResponse)
def ask(req: AskRequest) -> AskResponse:
    """Search → rank/select → assemble context → grounded LLM answer."""
    with _interactive_gpu_hold():
        return _run_ask(req)


@app.post("/ask/stream")
def ask_stream(req: AskRequest) -> StreamingResponse:
    """NDJSON progress stream for Ask UI status steps, then a final result event."""

    def events() -> Iterator[bytes]:
        with _interactive_gpu_hold():
            for evt in _ask_events(req):
                yield (json.dumps(evt) + "\n").encode("utf-8")

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/duplicates")
def duplicates(limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    groups = repo.list_duplicate_groups(limit=limit)
    return {"count": len(groups), "groups": groups}


@app.post("/ops/rebuild")
def rebuild(req: RebuildRequest) -> dict[str, Any]:
    if req.mode in ("fsi", "both"):
        # Indexer watches this flag and re-runs a full recursive scan.
        repo.set_state("rebuild_requested", utc_now())
        repo.set_state("last_rebuild_fsi", utc_now())
    if req.mode in ("rag", "both"):
        with repo.connect() as conn:
            conn.execute(
                """
                UPDATE files
                SET rag_status = 'pending'
                WHERE deleted = 0
                  AND content_type IN ('text', 'document')
                  AND extracted_text IS NOT NULL
                """
            )
        repo.set_state("last_rebuild_rag", utc_now())
    return {"status": "queued", "mode": req.mode}


@app.get("/ops/fs-health-scan")
def fs_health_scan_status() -> dict[str, Any]:
    """Return the current or last filesystem-health / RAG catch-up scan."""
    return current_scan_state()


@app.post("/ops/fs-health-scan")
def fs_health_scan_start() -> dict[str, Any]:
    """Check ext4+ filesystems and requeue /home files missing from RAG."""
    return start_scan(settings, repo)


def _snapshot_http_error(exc: SnapshotError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@app.get("/ops/disk-space")
def ops_disk_space(home: bool = Query(False)) -> dict[str, Any]:
    from marvinos_common.disk_space import disk_space_summary

    return disk_space_summary(repo, home_only=bool(home))


@app.get("/ops/diagnose")
def ops_diagnose(unit: str = Query("")) -> dict[str, Any]:
    from marvinos_common.diagnose import failed_units, gather_bundle

    chosen = unit.strip() or None
    return {"bundle": gather_bundle(unit=chosen), "failed_units": failed_units()}


@app.get("/ops/update/status")
def ops_update_status() -> dict[str, Any]:
    from marvinos_common.pre_update import last_pre_update
    from marvinos_common.snapshots import capability

    cap = capability()
    last = last_pre_update()
    return {
        "snapshots_supported": bool(cap.get("supported")),
        "reason": cap.get("reason") or "",
        "last_pre_update": last,
        "command": "sudo marvinos update",
    }


@app.post("/ops/snapshots/{snap_id}/unpin")
def snapshots_unpin(snap_id: str) -> dict[str, Any]:
    from marvinos_common.snapshots import unpin_snapshot

    return unpin_snapshot(snap_id)


@app.get("/ops/snapshots")
def snapshots_status() -> dict[str, Any]:
    """Return snapshot capability, schedule, space, and local generations."""
    return snapshot_overview()


@app.post("/ops/snapshots")
def snapshots_create(req: SnapshotCreateRequest | None = None) -> dict[str, Any]:
    """Start a paired @ + @home snapshot with /boot and ESP archives."""
    comment = (req.comment if req else "") or ""
    try:
        return start_create_async(comment=comment, kind="manual")
    except SnapshotError as exc:
        raise _snapshot_http_error(exc) from exc


@app.post("/ops/snapshots/prune")
def snapshots_prune() -> dict[str, Any]:
    try:
        return prune_snapshots()
    except SnapshotError as exc:
        raise _snapshot_http_error(exc) from exc


@app.get("/ops/snapshots/config")
def snapshots_config_get() -> dict[str, Any]:
    return load_snapshot_config()


@app.post("/ops/snapshots/config")
def snapshots_config_set(req: SnapshotConfigRequest) -> dict[str, Any]:
    payload = {k: v for k, v in req.model_dump().items() if v is not None}
    try:
        return save_snapshot_config(payload)
    except SnapshotError as exc:
        raise _snapshot_http_error(exc) from exc


@app.delete("/ops/snapshots/{snap_id}")
def snapshots_delete(snap_id: str) -> dict[str, Any]:
    try:
        return delete_snapshot(snap_id)
    except SnapshotError as exc:
        raise _snapshot_http_error(exc) from exc


@app.post("/ops/snapshots/{snap_id}/restore")
def snapshots_restore(snap_id: str) -> dict[str, Any]:
    try:
        return start_restore_async(snap_id)
    except SnapshotError as exc:
        raise _snapshot_http_error(exc) from exc


@app.get("/ops/snapshots/{snap_id}/browse")
def snapshots_browse(snap_id: str, path: str = Query("/")) -> dict[str, Any]:
    """List one directory inside a snapshot so a file or folder can be restored."""
    try:
        return browse_snapshot(snap_id, path)
    except SnapshotError as exc:
        raise _snapshot_http_error(exc) from exc


class SnapshotSendRequest(BaseModel):
    peer_id: str
    incremental: bool = False


class SnapshotReceiveApplyRequest(BaseModel):
    path: str


@app.get("/ops/snapshots/receive-capability")
def snapshots_receive_capability() -> dict[str, Any]:
    from marvinos_common.snapshot_transfer import receive_capability

    return receive_capability()


@app.post("/ops/snapshots/{snap_id}/send")
def snapshots_send(snap_id: str, req: SnapshotSendRequest) -> dict[str, Any]:
    from marvinos_common.snapshot_transfer import start_send_async

    try:
        return start_send_async(snap_id, req.peer_id, incremental=bool(req.incremental))
    except SnapshotError as exc:
        raise _snapshot_http_error(exc) from exc


@app.post("/ops/snapshots/receive-apply")
def snapshots_receive_apply(req: SnapshotReceiveApplyRequest) -> dict[str, Any]:
    from marvinos_common.snapshot_transfer import INCOMING_DIR, apply_received_tar

    path = Path(req.path).resolve()
    incoming = INCOMING_DIR.resolve()
    if incoming not in path.parents and path != incoming:
        raise HTTPException(status_code=400, detail="Snapshot receive path is not allowed.")
    try:
        return apply_received_tar(path)
    except SnapshotError as exc:
        raise _snapshot_http_error(exc) from exc
    finally:
        if path.is_file() and incoming in path.parents:
            path.unlink(missing_ok=True)


@app.post("/ops/snapshots/{snap_id}/restore-file")
def snapshots_restore_file(snap_id: str, req: SnapshotFileRestoreRequest) -> dict[str, Any]:
    """Restore a file, symlink, or folder from a snapshot onto the live system."""
    try:
        return restore_snapshot_file(
            snap_id,
            req.path,
            dest=req.dest,
            overwrite=bool(req.overwrite),
        )
    except SnapshotError as exc:
        raise _snapshot_http_error(exc) from exc


@app.get("/ops/vision-queue-dirs")
def vision_queue_dirs(
    depth: int = 5,
    limit: int = 20,
) -> dict[str, Any]:
    """Directories with the most pending/processing vision files."""
    depth = max(1, min(12, int(depth)))
    limit = max(1, min(100, int(limit)))
    directories = repo.vision_queue_directory_counts(depth=depth, limit=limit)
    return {
        "depth": depth,
        "limit": limit,
        "directories": directories,
        "total": sum(int(item.get("count") or 0) for item in directories),
    }


_INDEXER_UNITS = (
    "marvinos-indexer.service",
    "marvinos-rag-indexer.service",
    "marvinos-vision-indexer.service",
)


def _unit_active(unit: str) -> str:
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", unit],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return (proc.stdout or proc.stderr or "").strip() or "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"


def _systemctl_indexer_units(cmd: str) -> dict[str, str]:
    """Run systemctl {stop|start|restart} on FS/RAG/vision indexer units."""
    if cmd not in {"stop", "start", "restart"}:
        raise HTTPException(status_code=400, detail=f"unsupported systemctl action: {cmd}")
    try:
        proc = subprocess.run(
            ["systemctl", cmd, *_INDEXER_UNITS],
            check=False,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"systemctl {cmd} failed: {exc}",
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        raise HTTPException(status_code=500, detail=f"systemctl {cmd} failed: {detail}")
    after = {unit: _unit_active(unit) for unit in _INDEXER_UNITS}
    log.info("indexer services %s units=%s", cmd, after)
    return after


def _gpu_session_uid() -> int | None:
    principal = get_current_principal()
    if principal is None:
        return None
    try:
        return int(principal.uid)
    except (TypeError, ValueError):
        return None


def _gpu_session_response(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    status = gpu_session.public_status()
    out = {"ok": True, **status}
    if payload:
        out["lease_id"] = str(payload.get("lease_id") or "")
        out["expires_at"] = payload.get("expires_at")
    return out


@app.get("/gpu/session")
def gpu_session_status() -> dict[str, Any]:
    """Shared GPU session status. Whisper and TTS are never held by this lease."""
    return _gpu_session_response()


@app.post("/gpu/session")
def gpu_session_control(req: GpuSessionRequest) -> dict[str, Any]:
    """Acquire, refresh, or release the host GPU session lease.

    Any local app can use this. While the lease is active, other Ollama GPU
    work waits or is refused, including inbound fleet sessions. Whisper and
    TTS stay available. The holder sends ``X-MarvinOS-Gpu-Lease`` on later
    File API calls.
    """
    action = (req.action or "status").strip().lower()
    if action == "status":
        return _gpu_session_response()
    try:
        if action == "acquire":
            held = gpu_session.acquire(
                owner=req.owner,
                reason=req.reason,
                uid=_gpu_session_uid(),
                ttl_sec=req.ttl_sec,
            )
            return _gpu_session_response(held)
        if action == "refresh":
            held = gpu_session.refresh(req.lease_id, ttl_sec=req.ttl_sec)
            return _gpu_session_response(held)
        if action == "release":
            gpu_session.release(req.lease_id)
            return _gpu_session_response()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise HTTPException(status_code=400, detail="unknown GPU session action")


@app.post("/ops/indexing")
def set_indexing_paused(req: IndexingPauseRequest) -> dict[str, Any]:
    """Pause or resume FS / RAG / vision workers.

    Pause: set the DB flag and ``systemctl stop`` the indexer units.
    Resume: clear the flag and ``systemctl start`` them (fresh worker processes).
    """
    paused = bool(req.paused)
    repo.set_indexing_paused(paused)
    cmd = "stop" if paused else "start"
    units = _systemctl_indexer_units(cmd)
    return {
        "status": "paused" if paused else "running",
        "indexing_paused": paused,
        "action": cmd,
        "units": units,
    }


@app.post("/ops/indexer-services")
def indexer_services(req: IndexerServicesRequest) -> dict[str, Any]:
    """Start/stop/restart indexer systemd units so Ollama endpoint prefs are reloaded."""
    states = {unit: _unit_active(unit) for unit in _INDEXER_UNITS}
    if req.action == "status":
        return {"action": "status", "units": states, "indexing_paused": repo.indexing_paused()}

    if req.unpause and req.action in {"start", "restart"}:
        repo.set_indexing_paused(False)
    if req.action == "stop":
        repo.set_indexing_paused(True)

    after = _systemctl_indexer_units(req.action)
    return {
        "action": req.action,
        "units": after,
        "indexing_paused": repo.indexing_paused(),
    }


class OllamaGpusApplyRequest(BaseModel):
    """Optional; gpus already written by the desktop prefs before calling apply."""
    restart_indexers: bool = True


@app.get("/ops/ollama-gpus")
def list_ollama_gpus() -> dict[str, Any]:
    """Installed NVIDIA GPUs + saved enable/role prefs."""
    path = settings.config_dir / "ollama_gpus.json"
    saved: dict[str, Any] = {}
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            saved = {}
    hardware: list[dict[str, Any]] = []
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,uuid,memory.total",
                "--format=csv,noheader,nounits",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode == 0:
            for line in (proc.stdout or "").splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 4:
                    continue
                try:
                    hardware.append(
                        {
                            "index": int(parts[0]),
                            "name": parts[1],
                            "uuid": parts[2],
                            "memory_mib": int(float(parts[3])),
                        }
                    )
                except ValueError:
                    continue
    except (OSError, subprocess.TimeoutExpired):
        hardware = []
    return {"hardware": hardware, "config": saved, "path": str(path)}


@app.post("/ops/ollama-gpus")
def apply_ollama_gpus(req: OllamaGpusApplyRequest | None = None) -> dict[str, Any]:
    """Apply ollama_gpus.json (pin CUDA devices, start extra Ollama workers)."""
    req = req or OllamaGpusApplyRequest()
    script = Path("/opt/marvinos/native/bin/apply-ollama-gpus.sh")
    if not script.is_file():
        # Dev tree fallback.
        here = Path(__file__).resolve()
        candidate = here.parents[2] / "native" / "bin" / "apply-ollama-gpus.sh"
        if candidate.is_file():
            script = candidate
    if not script.is_file():
        raise HTTPException(status_code=500, detail=f"apply script missing: {script}")
    try:
        proc = subprocess.run(
            ["bash", str(script)],
            check=False,
            capture_output=True,
            text=True,
            timeout=180,
            env={
                **os.environ,
                "INDEXER_CONFIG_DIR": str(settings.config_dir),
            },
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=500, detail=f"apply-ollama-gpus failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip() or f"exit {proc.returncode}"
        raise HTTPException(status_code=500, detail=detail)

    units: dict[str, str] = {"ollama.service": _unit_active("ollama.service")}
    listed = subprocess.run(
        [
            "systemctl",
            "list-units",
            "--type=service",
            "--all",
            "--no-legend",
            "marvinos-ollama-gpu@*.service",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    for line in (listed.stdout or "").splitlines():
        parts = line.split()
        if parts and parts[0].startswith("marvinos-ollama-gpu@"):
            units[parts[0]] = _unit_active(parts[0])

    indexer_units: dict[str, str] = {}
    if req.restart_indexers:
        subprocess.run(
            ["systemctl", "restart", *_INDEXER_UNITS],
            check=False,
            capture_output=True,
            text=True,
            timeout=180,
        )
        indexer_units = {unit: _unit_active(unit) for unit in _INDEXER_UNITS}

    # Keep rag-concurrency.json URL→GPU map aligned with the new ports, and drop
    # Files status EMAs for endpoints that are no longer configured.
    try:
        from marvinos_common.rag_concurrency import remap_bench_to_gpus

        remap_bench_to_gpus(gpus_path=settings.config_dir / "ollama_gpus.json")
    except Exception as exc:
        log.info("rag-concurrency remap skipped err=%s", exc)
    try:
        repo.prune_endpoint_averages(keep_urls=_active_endpoint_urls())
    except Exception as exc:
        log.info("endpoint avg prune skipped err=%s", exc)

    # Ask/ranker hold long-lived OllamaClient URLs from process start. After a GPU
    # role/port change (e.g. dropping :11435), bounce them so the next Ask does
    # not hit Connection refused on a stopped worker.
    def _bounce_ask_stack() -> None:
        time.sleep(0.5)
        subprocess.run(
            [
                "systemctl",
                "restart",
                "marvinos-ranker.service",
                "marvinos-context-builder.service",
                "marvinos-file-api.service",
            ],
            check=False,
        )

    threading.Thread(target=_bounce_ask_stack, daemon=True).start()

    log.info("ollama GPUs applied units=%s indexers=%s", units, indexer_units)
    return {
        "status": "applied",
        "output": (proc.stdout or "").strip()[-2000:],
        "ollama_units": units,
        "indexer_units": indexer_units,
        "ask_stack_restarting": True,
    }


@app.post("/ops/reprocess")
def reprocess(req: ReprocessRequest) -> dict[str, Any]:
    if req.mode == "leak_cleanup":
        count = repo.queue_polluted_brand_reprocess()
        return {"status": "queued", "mode": "leak_cleanup", "count": count}
    if req.mode == "fact_card_refresh":
        materialized = repo.materialize_structured_fact_cards()
        count = repo.queue_thin_fact_card_reprocess()
        return {
            "status": "queued",
            "mode": "fact_card_refresh",
            "materialized": materialized,
            "count": count,
        }
    if req.mode == "vision_refresh":
        count = repo.queue_images_for_vision(path=req.path)
        return {"status": "queued", "mode": "vision_refresh", "count": count, "path": req.path}
    if req.path:
        repo.enqueue_job("reprocess", req.path, {"reason": "manual"})
        return {"status": "queued", "path": req.path}
    if req.prompt_name:
        from marvinos_common.prompts import PromptLoader

        loader = PromptLoader(settings.prompts_dir)
        try:
            version = loader.version(req.prompt_name)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        records = repo.files_needing_reprocess(req.prompt_name, version)
        for rec in records:
            repo.enqueue_job("reprocess", rec.path, {"reason": "prompt_version", "version": version})
        return {"status": "queued", "count": len(records), "prompt_version": version}
    raise HTTPException(
        status_code=400,
        detail="path, prompt_name, or mode=leak_cleanup|fact_card_refresh|vision_refresh required",
    )


def _failed_queue_ack_path() -> Path:
    return Path(settings.config_dir) / "failed_queue_acks.json"


def _failed_item_key(item: dict[str, Any]) -> str:
    return "|".join(
        [
            str(item.get("source") or ""),
            str(item.get("job_id") if item.get("job_id") is not None else ""),
            str(item.get("file_id") if item.get("file_id") is not None else ""),
            str(item.get("path") or ""),
            str(item.get("job_type") or ""),
        ]
    )


def _load_failed_queue_ack_state() -> dict[str, Any]:
    """Return ``{acks, unacks, ack_all_before}`` from disk."""
    path = _failed_queue_ack_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    items = raw.get("acks")
    if not isinstance(items, dict):
        items = {}
    acks: dict[str, dict[str, Any]] = {}
    for key, meta in items.items():
        k = str(key or "").strip()
        if not k:
            continue
        acks[k] = meta if isinstance(meta, dict) else {"acked_at": str(meta or "")}
    unacks_raw = raw.get("unacks")
    unacks: set[str] = set()
    if isinstance(unacks_raw, dict):
        unacks = {str(k).strip() for k in unacks_raw if str(k).strip()}
    elif isinstance(unacks_raw, list):
        unacks = {str(k).strip() for k in unacks_raw if str(k).strip()}
    before = str(raw.get("ack_all_before") or "").strip() or None
    return {"acks": acks, "unacks": unacks, "ack_all_before": before}


def _load_failed_queue_acks() -> dict[str, dict[str, Any]]:
    return _load_failed_queue_ack_state()["acks"]


def _save_failed_queue_ack_state(
    acks: dict[str, dict[str, Any]],
    *,
    unacks: set[str] | None = None,
    ack_all_before: str | None = None,
    clear_watermark: bool = False,
) -> None:
    path = _failed_queue_ack_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    prev = _load_failed_queue_ack_state()
    if unacks is None:
        unacks = set(prev.get("unacks") or set())
    if clear_watermark:
        before: str | None = None
    elif ack_all_before is not None:
        before = str(ack_all_before).strip() or None
    else:
        before = prev.get("ack_all_before")
    tmp = path.with_suffix(".tmp")
    payload = {
        "acks": acks,
        "unacks": sorted(unacks),
        "ack_all_before": before,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _save_failed_queue_acks(acks: dict[str, dict[str, Any]]) -> None:
    _save_failed_queue_ack_state(acks)


def _normalize_ts(value: str | None) -> str:
    """Normalize ISO timestamps so Z and +00:00 compare correctly."""
    s = str(value or "").strip()
    if not s:
        return ""
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Drop subseconds for stable watermark compares against second-resolution stamps.
    if "." in s and "+" in s:
        head, _, rest = s.partition(".")
        tz = rest[rest.find("+") :] if "+" in rest else rest[rest.find("-") :] if "-" in rest[1:] else ""
        s = head + (tz if tz.startswith(("+", "-")) else "")
    elif "." in s and s.count("-") >= 2:
        head, _, _frac = s.partition(".")
        s = head
    return s


def _failed_item_is_acked(
    item: dict[str, Any],
    *,
    acks: dict[str, dict[str, Any]],
    unacks: set[str],
    ack_all_before: str | None,
) -> bool:
    key = _failed_item_key(item)
    if key in unacks:
        return False
    if key in acks:
        return True
    if ack_all_before:
        updated = _normalize_ts(str(item.get("updated_at") or ""))
        before = _normalize_ts(ack_all_before)
        if updated and before and updated <= before:
            return True
    return False


def _failed_queue_with_acks(
    *,
    include_acked: bool = False,
    only_acked: bool = False,
    limit: int = 500,
    for_ack_all: bool = False,
) -> dict[str, Any]:
    """List failed items with ack overlays.

    Counts always use a full (keys-only) scan so the header badge is not capped
    at the UI page size. Stale ack pruning only runs against that complete key
    set — never against a truncated page (that was wiping ack-all results).
    """
    # Complete universe for counts + safe stale pruning. Ack-all reuses one full
    # fetch (with error text); normal UI uses a keys-only scan + a small page.
    if for_ack_all:
        page = repo.list_failed_queue(limit=None, keys_only=False)
        universe_items = list(page.get("items") or [])
        page_items = universe_items
        count_base = dict(page.get("counts") or {})
    else:
        universe = repo.list_failed_queue(limit=None, keys_only=True)
        universe_items = list(universe.get("items") or [])
        page = repo.list_failed_queue(limit=limit, keys_only=False)
        page_items = list(page.get("items") or [])
        count_base = dict(universe.get("counts") or {})
        count_base.update(page.get("counts") or {})

    live_keys = {_failed_item_key(it) for it in universe_items}
    state = _load_failed_queue_ack_state()
    acks: dict[str, dict[str, Any]] = state["acks"]
    unacks: set[str] = set(state.get("unacks") or set())
    ack_all_before: str | None = state.get("ack_all_before")
    # Only prune individual ack/unack keys against the full universe — never a
    # truncated UI page (that used to wipe acknowledge-all).
    stale_acks = [k for k in acks if k not in live_keys]
    stale_unacks = [k for k in unacks if k not in live_keys]
    if stale_acks or stale_unacks:
        for k in stale_acks:
            acks.pop(k, None)
        unacks -= set(stale_unacks)
        try:
            _save_failed_queue_ack_state(acks, unacks=unacks)
        except OSError:
            pass

    active = 0
    acked = 0
    for item in universe_items:
        if _failed_item_is_acked(
            item, acks=acks, unacks=unacks, ack_all_before=ack_all_before
        ):
            acked += 1
        else:
            active += 1

    # Watermark covers failures outside the hard-max fetch window too.
    db_est = int(count_base.get("db_total_est") or len(universe_items))
    if ack_all_before and db_est > len(universe_items):
        # Everything not loaded is older than the newest hard-max window and was
        # present at ack-all time → treat overflow as acknowledged.
        acked += db_est - len(universe_items)
        # active stays as counted among the loaded universe only.

    items_out: list[dict[str, Any]] = []
    for item in page_items:
        key = _failed_item_key(item)
        is_acked = _failed_item_is_acked(
            item, acks=acks, unacks=unacks, ack_all_before=ack_all_before
        )
        row = dict(item)
        row["acknowledged"] = is_acked
        row["ack_key"] = key
        if only_acked and not is_acked:
            continue
        if not include_acked and not only_acked and is_acked:
            continue
        items_out.append(row)

    counts = count_base
    counts["active"] = active
    counts["acked"] = acked
    counts["total"] = active if not include_acked and not only_acked else (
        acked if only_acked else active + acked
    )
    counts["shown"] = len(items_out)
    counts["universe"] = len(universe_items)
    return {
        "items": items_out,
        "counts": counts,
        "include_acked": bool(include_acked),
        "only_acked": bool(only_acked),
    }


def _match_failed_refs(
    live_items: list[dict[str, Any]],
    refs: list[FailedQueueItemRef],
    *,
    all_items: bool,
) -> list[dict[str, Any]]:
    if all_items:
        return list(live_items)
    wanted: set[str] = set()
    for ref in refs:
        wanted.add(
            _failed_item_key(
                {
                    "source": ref.source,
                    "job_id": ref.job_id,
                    "file_id": ref.file_id,
                    "path": ref.path or "",
                    "job_type": "",
                }
            )
        )
        # Also match without job_type (refs don't carry it).
        for it in live_items:
            if (
                str(it.get("source") or "") == ref.source
                and (it.get("job_id") == ref.job_id or (ref.job_id is None and it.get("job_id") is None))
                and (it.get("file_id") == ref.file_id or (ref.file_id is None and it.get("file_id") is None))
                and (not ref.path or str(it.get("path") or "") == ref.path)
            ):
                wanted.add(_failed_item_key(it))
    return [it for it in live_items if _failed_item_key(it) in wanted]


@app.get("/ops/failed-queue")
def get_failed_queue(
    limit: int = Query(500, ge=1, le=10000),
    include_acked: bool = Query(False),
    only_acked: bool = Query(False),
) -> dict[str, Any]:
    """List failed jobs/files. Default hides acknowledged items.

    ``counts.active`` / ``counts.acked`` reflect the full queue (not just this page).
    """
    return _failed_queue_with_acks(
        include_acked=bool(include_acked),
        only_acked=bool(only_acked),
        limit=limit,
    )


@app.post("/ops/failed-queue/reprocess")
def reprocess_failed_queue(req: FailedQueueReprocessRequest) -> dict[str, Any]:
    """Requeue selected failed items (or all failed items) for immediate retry."""
    if not req.all and not req.items:
        raise HTTPException(status_code=400, detail="Provide items or set all=true")
    # Reprocess clears acknowledgements for matched items so retries show again if they fail.
    live = repo.list_failed_queue(limit=None).get("items") or []
    matched = _match_failed_refs(
        live, req.items, all_items=bool(req.all)
    )
    if matched:
        acks = _load_failed_queue_acks()
        changed = False
        for it in matched:
            key = _failed_item_key(it)
            if key in acks:
                acks.pop(key, None)
                changed = True
        if changed:
            try:
                _save_failed_queue_acks(acks)
            except OSError:
                pass
    result = repo.requeue_failed_items(
        items=[it.model_dump() for it in req.items],
        all_failed=bool(req.all),
    )
    _invalidate_status_cache()
    return {"status": "requeued", **result}


@app.post("/ops/failed-queue/acknowledge")
def acknowledge_failed_queue(req: FailedQueueAckRequest) -> dict[str, Any]:
    """Mark selected (or all active) failed items as acknowledged / won't reprocess for now."""
    if not req.all and not req.items:
        raise HTTPException(status_code=400, detail="Provide items or set all=true")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state = _load_failed_queue_ack_state()
    acks: dict[str, dict[str, Any]] = state["acks"]
    unacks: set[str] = set(state.get("unacks") or set())

    if req.all:
        # Watermark covers every current failure (including beyond the list cap)
        # without writing hundreds of thousands of ack keys.
        before_count = int(
            (_failed_queue_with_acks(include_acked=False, limit=1).get("counts") or {}).get(
                "active"
            )
            or 0
        )
        try:
            _save_failed_queue_ack_state(
                {},
                unacks=set(),
                ack_all_before=now,
            )
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        refreshed = _failed_queue_with_acks(include_acked=False, limit=500)
        _invalidate_status_cache()
        return {
            "ok": True,
            "acknowledged": before_count,
            "failed_queue": refreshed,
            "summary": f"Acknowledged {before_count:,} failed item(s)",
        }

    payload = _failed_queue_with_acks(include_acked=True, limit=10_000)
    live = payload.get("items") or []
    active = [it for it in live if not it.get("acknowledged")]
    matched = _match_failed_refs(active, req.items, all_items=False)
    for it in matched:
        key = _failed_item_key(it)
        unacks.discard(key)
        acks[key] = {
            "acked_at": now,
            "path": it.get("path") or "",
            "filename": it.get("filename") or "",
            "source": it.get("source") or "",
            "job_type": it.get("job_type") or "",
            "error": str(it.get("error") or "")[:500],
        }
    try:
        _save_failed_queue_ack_state(acks, unacks=unacks)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    refreshed = _failed_queue_with_acks(include_acked=False, limit=500)
    _invalidate_status_cache()
    return {
        "ok": True,
        "acknowledged": len(matched),
        "failed_queue": refreshed,
        "summary": f"Acknowledged {len(matched)} failed item(s)",
    }


@app.post("/ops/failed-queue/unacknowledge")
def unacknowledge_failed_queue(req: FailedQueueAckRequest) -> dict[str, Any]:
    """Restore acknowledged items to the active failed queue list."""
    if not req.all and not req.items:
        raise HTTPException(status_code=400, detail="Provide items or set all=true")
    state = _load_failed_queue_ack_state()
    acks: dict[str, dict[str, Any]] = state["acks"]
    unacks: set[str] = set(state.get("unacks") or set())

    if req.all:
        before = int(
            (_failed_queue_with_acks(only_acked=True, limit=1).get("counts") or {}).get("acked")
            or 0
        )
        try:
            _save_failed_queue_ack_state({}, unacks=set(), clear_watermark=True)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        refreshed = _failed_queue_with_acks(only_acked=True, limit=500)
        _invalidate_status_cache()
        return {
            "ok": True,
            "unacknowledged": before,
            "failed_queue": refreshed,
            "summary": f"Unacknowledged {before:,} item(s)",
        }

    payload = _failed_queue_with_acks(only_acked=True, limit=10_000)
    acked_items = payload.get("items") or []
    matched = _match_failed_refs(acked_items, req.items, all_items=False)
    for it in matched:
        key = _failed_item_key(it)
        acks.pop(key, None)
        # Explicitly carve out of an ack-all watermark when present.
        if state.get("ack_all_before"):
            unacks.add(key)
    try:
        _save_failed_queue_ack_state(acks, unacks=unacks)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    refreshed = _failed_queue_with_acks(only_acked=True, limit=500)
    _invalidate_status_cache()
    return {
        "ok": True,
        "unacknowledged": len(matched),
        "failed_queue": refreshed,
        "summary": f"Unacknowledged {len(matched)} item(s)",
    }


def _read_env_key(path: Path, key: str) -> str:
    if not path.is_file():
        return ""
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def _load_peers_state() -> dict[str, Any]:
    pfile = Path(os.environ.get("MARVINOS_PEERS_FILE", "/etc/marvinos/peers.json"))
    if not pfile.is_file():
        return {"pair_codes": {}, "peers": {}}
    try:
        data = json.loads(pfile.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("pair_codes", {})
            data.setdefault("peers", {})
            return data
    except Exception:
        pass
    return {"pair_codes": {}, "peers": {}}


def _save_peers_state(data: dict[str, Any]) -> None:
    pfile = Path(os.environ.get("MARVINOS_PEERS_FILE", "/etc/marvinos/peers.json"))
    pfile.parent.mkdir(parents=True, exist_ok=True)
    tmp = pfile.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(pfile)


def _probe_link(link: dict[str, Any]) -> dict[str, Any]:
    """Live view of one outgoing link: reachable? GPUs? free slots? (short timeout)."""
    from marvinos_common import fleet_roster

    out: dict[str, Any] = {"reachable": False, "gpus": [], "slots_free": None, "error": ""}
    token = str(link.get("token") or "")
    try:
        with httpx.Client(verify=fleet_roster.peer_ssl_verify(str(link.get("url") or "")), timeout=2.5) as client:
            resp = client.get(
                f"{link['url']}/peer/status",
                headers={"Authorization": f"Bearer {token}"} if token else {},
            )
        if resp.status_code == 200:
            body = resp.json()
            out["reachable"] = True
            out["hostname"] = str(body.get("hostname") or "")
            out["gpus"] = [
                {
                    "name": str(g.get("name") or ""),
                    "mem_total_mib": g.get("mem_total_mib"),
                    "mem_free_mib": g.get("mem_free_mib"),
                    "util_percent": g.get("util_percent"),
                }
                for g in (body.get("gpus") or [])
                if isinstance(g, dict)
            ]
            limits = ((body.get("caller") or {}).get("limits")) or {}
            out["can_accept"] = {k: bool(v.get("can_accept_batch")) for k, v in limits.items()}
            roles = ((body.get("fair_share") or {}).get("roles")) or {}
            out["slots_free"] = {k: int(v.get("slots_free") or 0) for k, v in roles.items()}
        elif resp.status_code in (401, 403):
            out["error"] = "token rejected (peer revoked this host?)"
        else:
            out["error"] = f"HTTP {resp.status_code}"
    except Exception as exc:
        out["error"] = str(exc)[:160]
    return out


def _peer_links_view() -> list[dict[str, Any]]:
    """Outgoing Fleet Group GPU links with live reachability."""
    from concurrent.futures import ThreadPoolExecutor

    links = list(peer_links.load_links())
    if not links:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(links))) as pool:
        probes = list(pool.map(_probe_link, links))
    view = []
    for link, probe in zip(links, probes):
        view.append(
            {
                "peer_id": str(link.get("peer_id") or ""),
                "name": str(link.get("name") or link["url"]),
                "url": link["url"],
                "enabled": bool(link.get("enabled", True)),
                "use_gpu": bool(link.get("use_gpu", True)),
                "legacy": bool(link.get("legacy")),
                "fleet": bool(link.get("fleet")),
                "added_at": str(link.get("added_at") or ""),
                **probe,
            }
        )
    return view


def _restart_peer_dependents_later() -> None:
    def _go() -> None:
        time.sleep(0.5)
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


@app.get("/ops/peer/status")
def ops_peer_status() -> dict[str, Any]:
    import socket

    sys_env = Path("/etc/marvinos/system.env")
    peer_env = Path(os.environ.get("MARVINOS_PEER_ENV", "/etc/marvinos/peer.env"))
    mode = _read_env_key(sys_env, "MARVINOS_MODE") or "full"
    gw_state = _unit_active("marvinos-peer-gateway.service")
    fair_share: dict[str, Any] | None = None
    if gw_state == "active":
        try:
            cert_p = Path(os.environ.get("MARVINOS_PEER_TLS_CERT", "/etc/marvinos/peer-tls/cert.pem"))
            local_verify: str | bool = str(cert_p) if cert_p.is_file() else False
            admin_headers: dict[str, str] = {}
            if _LOCAL_API_TOKEN:
                admin_headers[TOKEN_HEADER] = _LOCAL_API_TOKEN
            with httpx.Client(verify=local_verify, timeout=3.0) as client:
                # Prefer loopback HTTP if gateway also listens plain locally;
                # otherwise hit the public HTTPS port with local cert verify.
                for url in (
                    "http://127.0.0.1:8443/peer/admin/status",
                    "https://127.0.0.1:8443/peer/admin/status",
                ):
                    try:
                        resp = client.get(url, headers=admin_headers)
                        if resp.status_code == 200:
                            fair_share = resp.json()
                            break
                    except Exception:
                        continue
        except Exception:
            fair_share = None
    return {
        "mode": mode,
        "hostname": socket.gethostname(),
        "fqdn": socket.getfqdn(),
        "gateway_active": gw_state == "active",
        "gateway_state": gw_state,
        "links": _peer_links_view(),
        "paired_provider": _read_env_key(peer_env, "MARVINOS_PEER_URL"),
        "paired_collection": _read_env_key(peer_env, "QDRANT_COLLECTION")
        or _read_env_key(peer_env, "MARVINOS_PEER_COLLECTION"),
        "peers": [],
        "fair_share": fair_share,
        "fleet": _fleet_group_status(fair_share),
    }


def _fleet_group_status(fair_share: dict[str, Any] | None = None) -> dict[str, Any]:
    from marvinos_common import fleet_roster, fleet_sync_state

    node = fleet_roster.load_node()
    roster = fleet_roster.load_roster()
    sync_state = _unit_active("marvinos-fleet-sync.service")
    replicas_meta = (fair_share or {}).get("replicas") or {}
    if not node or not roster:
        return {
            "initialized": False,
            "sync_service_state": sync_state,
            "members": [],
        }
    payload = roster.get("payload") or {}
    members_out = []
    for m in payload.get("members") or []:
        if not isinstance(m, dict):
            continue
        nid = str(m.get("node_id") or "")
        rep = replicas_meta.get(nid) if isinstance(replicas_meta, dict) else None
        members_out.append(
            {
                "node_id": nid,
                "name": str(m.get("name") or nid),
                "role": str(m.get("role") or "thin"),
                "url": str(m.get("url") or ""),
                "collection": str(m.get("collection") or ""),
                "status": str(m.get("status") or "active"),
                "is_self": nid == str(node.get("node_id") or ""),
                "sql_rows": (rep or {}).get("sql_rows"),
                "sql_seq": (rep or {}).get("sql_seq"),
                "rag_seq": (rep or {}).get("rag_seq"),
            }
        )
    members_out.sort(key=lambda x: (x["status"] != "active", x["role"] != "thick", x["name"].lower()))
    return {
        "initialized": True,
        "fleet_id": str(node.get("fleet_id") or ""),
        "node_id": str(node.get("node_id") or ""),
        "name": str(node.get("name") or ""),
        "role": str(node.get("role") or ""),
        "url": str(node.get("url") or ""),
        "collection": str(node.get("collection") or ""),
        "has_ca_key": fleet_roster.has_ca_key(),
        "roster_version": int(payload.get("version") or 0),
        "updated_at": str(payload.get("updated_at") or ""),
        "sync_service_state": sync_state,
        "replica_count": len(fleet_sync_state.list_replica_dbs()),
        "members": members_out,
    }


def _restart_fleet_dependents_later(include_gateway: bool = False) -> None:
    def _go() -> None:
        time.sleep(0.5)
        units = [
            "marvinos-ranker.service",
            "marvinos-context-builder.service",
            "marvinos-indexer.service",
            "marvinos-rag-indexer.service",
            "marvinos-vision-indexer.service",
            "marvinos-fleet-sync.service",
            "marvinos-web.service",
            "marvinos-file-api.service",
        ]
        if include_gateway:
            units.insert(0, "marvinos-peer-gateway.service")
        subprocess.run(["systemctl", "restart", *units], check=False)

    threading.Thread(target=_go, daemon=True).start()


class FleetInitOpsRequest(BaseModel):
    name: str = ""
    host: str = ""
    url: str = ""
    port: int = 8443
    force: bool = False


class FleetInviteOpsRequest(BaseModel):
    name: str = ""
    role: str = ""
    host: str = ""
    port: int = 8443
    ttl: int = 600


class FleetJoinPreviewRequest(BaseModel):
    provider: str


class FleetJoinOpsRequest(BaseModel):
    provider: str
    code: str
    role: str = ""
    url: str = ""
    name: str = ""
    fingerprint: str = ""
    trust_first_use: bool = False


class FleetRevokeOpsRequest(BaseModel):
    target: str


@app.post("/ops/fleet/init")
def ops_fleet_init(req: FleetInitOpsRequest) -> dict[str, Any]:
    import socket
    from marvinos_common import fleet_roster

    mode = (_read_env_key(Path("/etc/marvinos/system.env"), "MARVINOS_MODE") or "full").strip().lower()
    if mode == "thin":
        raise HTTPException(status_code=400, detail="Only thick (full/provider) hosts can initialize a Fleet Group")
    host = (req.host or socket.getfqdn()).strip()
    url = (req.url or f"https://{host}:{int(req.port)}").strip()
    name = (req.name or socket.gethostname()).strip()
    tls_cert = Path(os.environ.get("MARVINOS_PEER_TLS_CERT", "/etc/marvinos/peer-tls/cert.pem"))
    cert_pem, cert_fp = fleet_roster.cert_pem_and_fingerprint(tls_cert)
    try:
        res = fleet_roster.init_fleet(
            name=name, url=url, cert_pem=cert_pem, cert_sha256=cert_fp, force=bool(req.force)
        )
    except fleet_roster.FleetRosterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _restart_fleet_dependents_later(include_gateway=True)
    return {"ok": True, "node": res["node"], "version": 1}


@app.post("/ops/fleet/invite")
def ops_fleet_invite(req: FleetInviteOpsRequest) -> dict[str, Any]:
    import secrets
    import socket
    from marvinos_common import fleet_roster

    if not fleet_roster.is_fleet_member():
        raise HTTPException(
            status_code=400, detail="Initialize or join a Fleet Group as a thick host first"
        )
    if not fleet_roster.has_root_key():
        raise HTTPException(
            status_code=403,
            detail=(
                "Cluster root key is sealed; unlock before inviting "
                "(sudo marvinos-peer fleet root unlock --key <backup>)"
            ),
        )
    state = _load_peers_state()
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = (
        "MVO-"
        + "".join(secrets.choice(alphabet) for _ in range(4))
        + "-"
        + "".join(secrets.choice(alphabet) for _ in range(4))
    )
    peer_id = secrets.token_hex(6)
    ttl = max(60, min(86400, int(req.ttl)))
    state.setdefault("pair_codes", {})[code] = {
        "name": (req.name or f"node-{peer_id[:6]}").strip(),
        "peer_id": peer_id,
        "fleet_invite": True,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "expires_ts": time.time() + ttl,
    }
    _save_peers_state(state)
    node = fleet_roster.load_node() or {}
    join_url = (
        f"https://{req.host.strip()}:{int(req.port)}"
        if req.host.strip()
        else str(node.get("url") or f"https://{socket.getfqdn()}:{int(req.port)}")
    )
    fp = ""
    tls_cert = Path(os.environ.get("MARVINOS_PEER_TLS_CERT", "/etc/marvinos/peer-tls/cert.pem"))
    try:
        _pem, fp = fleet_roster.cert_pem_and_fingerprint(tls_cert)
    except Exception:
        fp = ""
    fp_arg = f" --fingerprint {fp}" if fp else ""
    cmd = f"sudo marvinos-peer fleet join {join_url} --code {code}{fp_arg}"
    return {
        "ok": True,
        "code": code,
        "provider": join_url,
        "command": cmd,
        "cert_sha256": fp,
        "ttl": ttl,
    }


def _normalize_fleet_provider(raw: str) -> str:
    from marvinos_common.peer_trust import PeerTrustError, assert_join_target_allowed

    provider = (raw or "").strip().rstrip("/")
    if not provider:
        raise HTTPException(status_code=400, detail="Provider host or URL required")
    if not provider.startswith("http://") and not provider.startswith("https://"):
        provider = f"https://{provider}:8443"
    try:
        return assert_join_target_allowed(provider)
    except PeerTrustError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _fleet_join_preview(provider: str) -> dict[str, Any]:
    from marvinos_common.peer_trust import PeerTrustError, fetch_provider_pem, tofu_pq_ssl_context

    try:
        _pem, fp = fetch_provider_pem(provider)
        tofu_ctx = tofu_pq_ssl_context(
            provider,
            expected_sha256=fp,
            require_fingerprint=True,
        )
    except PeerTrustError as exc:
        raise HTTPException(status_code=502, detail=f"Could not read {provider}: {exc}") from exc
    try:
        with httpx.Client(verify=tofu_ctx, timeout=10.0) as client:
            resp = client.get(f"{provider}/peer/health")
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach {provider}: {exc}") from exc
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=resp.text[:300])
    data = resp.json() if resp.content else {}
    if not isinstance(data, dict):
        data = {}
    hostname = str(data.get("hostname") or data.get("fqdn") or provider)
    return {
        "ok": True,
        "provider": provider,
        "hostname": hostname,
        "fqdn": str(data.get("fqdn") or hostname),
        "cert_sha256": str(data.get("cert_sha256") or fp),
        "fleet_id": str(data.get("fleet_id") or ""),
    }


@app.post("/ops/fleet/join/preview")
def ops_fleet_join_preview(req: FleetJoinPreviewRequest) -> dict[str, Any]:
    provider = _normalize_fleet_provider(req.provider)
    return _fleet_join_preview(provider)


@app.post("/ops/fleet/join")
def ops_fleet_join(req: FleetJoinOpsRequest) -> dict[str, Any]:
    import socket
    from marvinos_common import fleet_roster
    from marvinos_common.peer_trust import (
        PeerTrustError,
        tofu_pq_ssl_context,
        trust_env_lines,
    )

    provider = _normalize_fleet_provider(req.provider)
    code = req.code.strip().upper()
    if not code:
        raise HTTPException(status_code=400, detail="Invite code required")

    mode = (_read_env_key(Path("/etc/marvinos/system.env"), "MARVINOS_MODE") or "full").strip().lower()
    role = "thin" if mode == "thin" else "thick"
    my_url = req.url.strip()
    cert_pem = ""
    cert_fp = ""
    if role == "thick":
        if not my_url:
            my_url = f"https://{socket.getfqdn()}:8443"
        elif "://" not in my_url:
            my_url = f"https://{my_url}:8443"
        tls_cert = Path(os.environ.get("MARVINOS_PEER_TLS_CERT", "/etc/marvinos/peer-tls/cert.pem"))
        cert_pem, cert_fp = fleet_roster.cert_pem_and_fingerprint(tls_cert)

    fingerprint = (req.fingerprint or "").strip()
    if not fingerprint and not req.trust_first_use:
        fingerprint = str(_fleet_join_preview(provider).get("cert_sha256") or "")
    try:
        tofu_ctx = tofu_pq_ssl_context(
            provider,
            expected_sha256=fingerprint,
            require_fingerprint=not bool(req.trust_first_use),
        )
    except PeerTrustError as exc:
        raise HTTPException(status_code=502, detail=f"Fleet join refused for {provider}: {exc}") from exc

    try:
        with httpx.Client(verify=tofu_ctx, timeout=25.0) as client:
            resp = client.post(
                f"{provider}/peer/fleet/join",
                json={
                    "code": code,
                    "client_hostname": (req.name or socket.gethostname()).strip(),
                    "role": role,
                    "url": my_url,
                    "cert_pem": cert_pem,
                    "cert_sha256": cert_fp,
                },
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach {provider}: {exc}") from exc
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=resp.text[:300])
    data = resp.json()
    node = {
        "fleet_id": str(data["fleet_id"]),
        "node_id": str(data["node_id"]),
        "name": str(data["name"]),
        "role": str(data["role"]),
        "url": my_url if data["role"] == "thick" else "",
        "collection": str(data["collection"]),
        "token": str(data["token"]),
        "cert_sha256": cert_fp if data["role"] == "thick" else "",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        fleet_roster.install_joined_fleet(
            node=node,
            ca_pub_pem=str(data["ca_pub"]),
            ca_key_pem=str(data.get("ca_key") or ""),
            signed_roster=data["roster"],
        )
    except fleet_roster.FleetRosterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Keep peer.env aligned for env-only consumers (tokens live in secrets store).
    from marvinos_common import secrets_store

    peer_env = Path(os.environ.get("MARVINOS_PEER_ENV", "/etc/marvinos/peer.env"))
    ca_path = fleet_roster.peer_ca_bundle_file()
    token = node["token"]
    collection = node["collection"]
    header = [
        f"# Fleet Group {node['fleet_id']} joined via {provider}",
        f"MARVINOS_PEER_ID={node['node_id']}",
        f"MARVINOS_PEER_URL={provider}",
    ]
    extra: list[str] = []
    if node["role"] == "thin":
        extra.extend(
            [
                f"OLLAMA_BASE_URL={provider}/peer/ollama",
                f"QDRANT_URI={provider}/peer/qdrant",
                f"QDRANT_COLLECTION={collection}",
                f"MARVINOS_WHISPER_URL={provider}/peer/whisper",
                f"MARVINOS_TTS_URL={provider}/peer/tts",
            ]
        )
    if ca_path.is_file():
        extra.extend(trust_env_lines(ca_path))
    secrets_store.write_peer_env(
        peer_env, header_lines=header, token=token, extra_lines=extra
    )

    _restart_fleet_dependents_later(include_gateway=(node["role"] == "thick"))
    return {
        "ok": True,
        "fleet_id": node["fleet_id"],
        "node_id": node["node_id"],
        "role": node["role"],
        "collection": collection,
        "restarting": True,
    }


@app.post("/ops/fleet/revoke")
def ops_fleet_revoke(req: FleetRevokeOpsRequest) -> dict[str, Any]:
    from marvinos_common import fleet_roster

    if not fleet_roster.has_root_key():
        raise HTTPException(
            status_code=403,
            detail=(
                "Cluster root key is sealed; unlock before revoking "
                "(sudo marvinos-peer fleet root unlock --key <backup>)"
            ),
        )
    signed, count = fleet_roster.revoke_member(req.target)
    if not count or not signed:
        raise HTTPException(status_code=404, detail=f"No active fleet member matching '{req.target}'")
    tok = fleet_roster.my_fleet_token()
    if tok:
        hdrs = {"Authorization": f"Bearer {tok}"}
        for m in fleet_roster.active_thick_members(exclude_self=True):
            url = str(m.get("url") or "").rstrip("/")
            if not url:
                continue
            try:
                with httpx.Client(timeout=5.0, verify=fleet_roster.peer_ssl_verify(url)) as client:
                    client.post(f"{url}/peer/fleet/roster", headers=hdrs, json=signed)
            except Exception:
                pass
    return {"ok": True, "revoked": count, "version": int((signed.get("payload") or {}).get("version") or 0)}


@app.post("/ops/fleet/sync")
def ops_fleet_sync() -> dict[str, Any]:
    from marvinos_common import fleet_roster

    if not fleet_roster.is_fleet_member():
        raise HTTPException(status_code=400, detail="Not a member of a Fleet Group")
    tok = fleet_roster.my_fleet_token()
    hdrs = {"Authorization": f"Bearer {tok}"}
    updated = False
    for m in fleet_roster.active_thick_members(exclude_self=True):
        url = str(m.get("url") or "").rstrip("/")
        if not url:
            continue
        try:
            with httpx.Client(timeout=6.0, verify=fleet_roster.peer_ssl_verify(url)) as client:
                r = client.get(f"{url}/peer/fleet/roster", headers=hdrs)
            if r.status_code == 200:
                ok, _ = fleet_roster.merge_signed_roster(r.json())
                if ok:
                    updated = True
        except Exception:
            pass
    roster = fleet_roster.load_roster() or {}
    return {
        "ok": True,
        "updated": updated,
        "version": int((roster.get("payload") or {}).get("version") or 0),
    }


@app.post("/ops/peer/link/use")
def ops_peer_link_use(req: PeerLinkUseRequest) -> dict[str, Any]:
    """Turn use of a linked host's GPUs on or off without forgetting the pairing."""
    rec = peer_links.update_link(req.target.strip(), use_gpu=bool(req.use_gpu))
    if rec is None:
        raise HTTPException(status_code=404, detail=f"No link matching '{req.target}'")
    _restart_peer_dependents_later()
    return {"status": "updated", "name": rec.get("name"), "use_gpu": bool(rec.get("use_gpu"))}


@app.post("/ops/peer/unlink")
def ops_peer_unlink(req: PeerRevokeRequest) -> dict[str, Any]:
    """Forget an outgoing link: stop using that host's GPUs.

    Works for manual peer-links, legacy peer.env, and fleet-roster thick members
    (fleet membership itself is unchanged — revoke under Fleet Group for that).
    """
    target = (req.target or "").strip()
    link = next((x for x in peer_links.load_links() if peer_links._match(x, target)), None)
    if link is None:
        raise HTTPException(status_code=404, detail=f"No link matching '{target}'")
    was_fleet = bool(link.get("fleet"))
    if not peer_links.remove_link(target):
        raise HTTPException(status_code=404, detail=f"No link matching '{target}'")
    try:
        peer_links.purge_manual_endpoint(link["url"], settings.config_dir)
    except Exception:
        pass
    _restart_peer_dependents_later()
    out: dict[str, Any] = {
        "status": "unlinked",
        "name": link.get("name"),
        "url": link["url"],
        "fleet": was_fleet,
    }
    if was_fleet:
        out["note"] = (
            "Stopped using this host's GPUs. It remains a Fleet Group member until "
            "revoked (requires unlocked cluster root key)."
        )
    return out


def _exclusion_request_paths(paths: list[str], path: str = "") -> list[str]:
    collected = [str(item).strip() for item in paths if str(item).strip()]
    single = (path or "").strip()
    if single:
        collected.append(single)
    if not collected:
        raise HTTPException(status_code=400, detail="At least one path is required")
    return collected


def _dequeue_excluded_paths(paths: list[str]) -> dict[str, int]:
    dropped = 0
    jobs = 0
    for pref in paths:
        dropped += repo.mark_deleted_under_prefix(pref)
        jobs += repo.drop_jobs_under_prefix(pref)
    return {"marked_deleted": dropped, "dropped_jobs": jobs}


def _restart_indexers_unless_paused(restart: bool) -> tuple[dict[str, str], bool]:
    """Reload indexers after an exclusion change without clearing a pause."""
    if not restart:
        return {}, False
    if repo.indexing_paused():
        return {unit: _unit_active(unit) for unit in _INDEXER_UNITS}, False
    return _systemctl_indexer_units("restart"), True


@app.get("/ops/exclusions")
def ops_get_exclusions(path: str | None = Query(default=None)) -> dict[str, Any]:
    """Read excluded paths (same file as desktop Directory setup)."""
    ex_file = exclusions_file(settings.config_dir)
    paths = load_exclusion_paths(ex_file)
    payload: dict[str, Any] = {"paths": paths, "config_file": str(ex_file)}
    target = (path or "").strip()
    if target:
        membership = rag_membership(
            target,
            scan_roots=[str(root) for root in settings.resolved_scan_roots()],
            name_exclusions=settings.resolved_exclusions(),
            exclude_hidden=settings.exclude_hidden,
            path_prefixes=paths,
        )
        payload["path"] = target
        payload.update(membership)
    return payload


@app.post("/ops/exclusions")
def ops_save_exclusions(req: ExclusionsUpdateRequest) -> dict[str, Any]:
    """Save excluded directory paths and optionally restart indexers."""
    ex_file = exclusions_file(settings.config_dir)
    previous = set(load_exclusion_paths(ex_file))
    cleaned = save_exclusion_paths(ex_file, list(req.paths))
    added = [item for item in cleaned if item not in previous]
    dequeued = _dequeue_excluded_paths(added) if added else {"marked_deleted": 0, "dropped_jobs": 0}
    units, restarted = _restart_indexers_unless_paused(req.restart_indexers)
    return {
        "status": "saved",
        "paths": cleaned,
        "count": len(cleaned),
        "units": units,
        "restarted": restarted,
        "indexing_paused": repo.indexing_paused(),
        **dequeued,
    }


@app.post("/ops/exclusions/path")
def ops_set_exclusion_path(req: ExclusionPathRequest) -> dict[str, Any]:
    """Exclude or include one or more files/folders from indexing and RAG."""
    ex_file = exclusions_file(settings.config_dir)
    try:
        targets = _exclusion_request_paths(req.paths, req.path)
        result = set_paths_excluded(ex_file, targets, excluded=bool(req.excluded))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    dequeued = {"marked_deleted": 0, "dropped_jobs": 0}
    if req.excluded and result["changed"]:
        dequeued = _dequeue_excluded_paths(result["changed"])
    units, restarted = _restart_indexers_unless_paused(
        req.restart_indexers and bool(result["changed"])
    )
    return {
        "status": "excluded" if req.excluded else "included",
        "paths": result["paths"],
        "changed": result["changed"],
        "blocked": result["blocked"],
        "excluded": bool(req.excluded),
        "units": units,
        "restarted": restarted,
        "indexing_paused": repo.indexing_paused(),
        **dequeued,
    }


@app.get("/ops/llmworker/deploy.zip")
def ops_llmworker_deploy_zip() -> Response:
    """Admin download: zip of Docker Extras/LLMWorker for deploying on another host."""
    from marvinos_common import llmworker as _llmworker

    try:
        payload = _llmworker.build_deploy_zip()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"deploy zip failed: {exc}") from exc
    return Response(
        content=payload,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="marvinos-llmworker-deploy.zip"',
            "Content-Length": str(len(payload)),
        },
    )


@app.get("/ops/ollama-endpoints")
def ops_get_ollama_endpoints() -> dict[str, Any]:
    """Read local GPU config + Ollama endpoints config (same files as desktop Connection)."""
    ep_file = settings.config_dir / "ollama_endpoints.json"
    gpu_file = settings.config_dir / "ollama_gpus.json"
    endpoints: dict[str, Any] = {
        "local": {"text": True, "rag": True, "vision": True},
        "local_name": "",
        "extras": [],
    }
    if ep_file.is_file():
        try:
            raw = json.loads(ep_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if isinstance(raw.get("local"), dict):
                    endpoints["local"] = {
                        "text": bool(raw["local"].get("text", True)),
                        "rag": bool(raw["local"].get("rag", True)),
                        "vision": bool(raw["local"].get("vision", True)),
                    }
                endpoints["local_name"] = str(raw.get("local_name") or "")
                extras_out = []
                for item in raw.get("endpoints") or raw.get("extras") or []:
                    if isinstance(item, dict) and item.get("url"):
                        url = str(item.get("url") or "").strip()
                        mtls_default = url.startswith("https://") and ":11443" in url
                        extras_out.append(
                            {
                                "url": url,
                                "name": str(item.get("name") or "").strip(),
                                "text": bool(item.get("text", True)),
                                "rag": bool(item.get("rag", True)),
                                "vision": bool(item.get("vision", True)),
                                "mtls": bool(item["mtls"]) if "mtls" in item else mtls_default,
                                "require_attestation": bool(item["require_attestation"])
                                if "require_attestation" in item
                                else mtls_default,
                            }
                        )
                    elif isinstance(item, str) and item.strip():
                        url = item.strip()
                        mtls_default = url.startswith("https://") and ":11443" in url
                        extras_out.append(
                            {
                                "url": url,
                                "name": "",
                                "text": True,
                                "rag": True,
                                "vision": True,
                                "mtls": mtls_default,
                                "require_attestation": mtls_default,
                            }
                        )
                endpoints["extras"] = extras_out
        except Exception:
            pass
    gpus_info = list_ollama_gpus()
    saved_gpus: list[dict[str, Any]] = []
    if gpu_file.is_file():
        try:
            raw_g = json.loads(gpu_file.read_text(encoding="utf-8"))
            if isinstance(raw_g, dict) and isinstance(raw_g.get("gpus"), list):
                saved_gpus = raw_g["gpus"]
        except Exception:
            pass
    return {
        "endpoints": endpoints,
        "gpus": gpus_info.get("gpus") or saved_gpus,
        "config_dir": str(settings.config_dir),
    }


@app.post("/ops/ollama-endpoints")
def ops_save_ollama_endpoints(req: OllamaEndpointsUpdateRequest) -> dict[str, Any]:
    """Save Ollama endpoints + local GPU selections and apply/restart like desktop Connection."""
    ep_file = settings.config_dir / "ollama_endpoints.json"
    gpu_file = settings.config_dir / "ollama_gpus.json"
    settings.config_dir.mkdir(parents=True, exist_ok=True)

    clean_extras = []
    urls = []
    for item in req.extras or []:
        url = str(item.get("url") or "").strip().rstrip("/")
        if not url:
            continue
        urls.append(url)
        mtls_default = url.startswith("https://") and ":11443" in url
        clean_extras.append(
            {
                "url": url,
                "name": str(item.get("name") or "").strip(),
                "text": bool(item.get("text", True)),
                "rag": bool(item.get("rag", True)),
                "vision": bool(item.get("vision", True)),
                "mtls": bool(item["mtls"]) if "mtls" in item else mtls_default,
                "require_attestation": bool(item["require_attestation"])
                if "require_attestation" in item
                else mtls_default,
            }
        )
    ep_payload = {
        "local": {
            "text": bool(req.local.get("text", True)),
            "rag": bool(req.local.get("rag", True)),
            "vision": bool(req.local.get("vision", True)),
        },
        "local_name": (req.local_name or "").strip(),
        "extra_urls": urls,
        "endpoints": clean_extras,
    }
    ep_file.write_text(json.dumps(ep_payload, indent=2) + "\n", encoding="utf-8")
    try:
        ep_file.chmod(0o660)
    except OSError:
        pass

    if req.gpus is not None:
        gpu_payload = {"gpus": req.gpus}
        gpu_file.write_text(json.dumps(gpu_payload, indent=2) + "\n", encoding="utf-8")
        try:
            gpu_file.chmod(0o660)
        except OSError:
            pass

    applied: dict[str, Any] = {}
    if req.apply_and_restart:
        try:
            applied = apply_ollama_gpus(OllamaGpusApplyRequest(restart_indexers=True))
        except Exception:
            applied = {"indexer_units": _systemctl_indexer_units("restart")}
    else:
        # Still drop status rows / remapped bench entries for removed remotes.
        try:
            from marvinos_common.rag_concurrency import remap_bench_to_gpus

            remap_bench_to_gpus(gpus_path=settings.config_dir / "ollama_gpus.json")
        except Exception:
            pass
        try:
            # Temporarily clear settings cache so resolved URLs match the new file.
            from marvinos_common.config import get_settings

            get_settings.cache_clear()
            repo.prune_endpoint_averages(keep_urls=_active_endpoint_urls())
        except Exception:
            pass
        # Endpoint role/URL edits still need sticky workers rebuilt even when
        # GPU apply is skipped.
        try:
            applied = {
                "indexer_units": _systemctl_indexer_units("restart"),
            }
        except Exception as exc:
            applied = {"indexer_restart_error": str(exc)}
    return {"status": "saved", "endpoints": ep_payload, "applied": applied}


def _indexed_record_for_path(path: str):
    from marvinos_common.config import host_path_to_container

    rec = repo.get_by_path(path)
    if not rec:
        mapped = host_path_to_container(path, settings)
        rec = repo.get_by_path(str(mapped))
    if not rec:
        raise HTTPException(status_code=404, detail="File not in index")
    _require_path_access(rec.path)
    return rec


@app.post("/open")
def open_file(req: OpenFileRequest) -> dict[str, Any]:
    """Proxy open request to host desktop agent (same-origin for HTTPS UI)."""
    rec = _indexed_record_for_path(req.path)
    host_path = to_host_path(rec.path)
    try:
        return _agent_open_host_path(host_path)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"desktop agent unreachable at {settings.desktop_agent_url}: {exc}",
        ) from exc


@app.post("/reveal")
def reveal_file(req: OpenFileRequest) -> dict[str, Any]:
    """Open the containing folder of an indexed file on the host desktop."""
    rec = _indexed_record_for_path(req.path)
    host_path = to_host_path(rec.path)
    folder = str(Path(host_path).parent)
    try:
        result = _agent_open_host_path(folder)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"desktop agent unreachable at {settings.desktop_agent_url}: {exc}",
        ) from exc
    result["path"] = folder
    result["file_path"] = host_path
    return result


@app.get("/config/public")
def public_config() -> dict[str, Any]:
    return {
        "desktop_agent_url": settings.desktop_agent_url,
        "search_modes": ["filesystem", "rag", "both"],
        "rag_enabled": settings.rag_enabled,
        "ask_enabled": True,
        "enforce_user_access": bool(settings.enforce_user_access),
    }


from capability_api import register_capability_routes  # noqa: E402
from chat_api import register_chat_routes  # noqa: E402
from models_api import register_model_routes  # noqa: E402
from generator_api import register_generator_routes  # noqa: E402
from office_api import register_office_routes  # noqa: E402
from vision_api import register_vision_routes  # noqa: E402

register_capability_routes(
    app,
    repo=repo,
    interactive_hold=_interactive_gpu_hold,
    require_path_access=_require_path_access,
    to_host_path=to_host_path,
)
register_model_routes(app, repo=repo)
register_office_routes(app)
register_generator_routes(app)
register_vision_routes(
    app,
    repo=repo,
    may_read=_principal_may_read,
    require_path_access=_require_path_access,
    to_host_path=to_host_path,
    rag_enabled=lambda: bool(settings.rag_enabled),
    open_host_path=_agent_open_host_path,
    match_threshold=lambda kind: (
        float(settings.face_match_threshold)
        if kind == "person"
        else float(settings.object_match_threshold)
    ),
    current_principal=get_current_principal,
)


def _launch_chat_via_agent(payload: dict[str, Any]) -> dict[str, Any]:
    """Ask the desktop agent to start or present MarvinOS Chat for this user."""
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                f"{settings.desktop_agent_url.rstrip('/')}/launch-chat",
                json=payload,
                headers=_desktop_agent_headers(),
            )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"desktop agent unreachable at {settings.desktop_agent_url}: {exc}",
        ) from exc
    try:
        body = resp.json()
    except Exception:
        body = {}
    if resp.status_code >= 400:
        detail = body.get("detail") or body.get("status") or f"desktop agent HTTP {resp.status_code}"
        raise HTTPException(status_code=resp.status_code if resp.status_code in {400, 403, 404, 503} else 502, detail=detail)
    return body if isinstance(body, dict) else {"status": "launched"}


register_chat_routes(
    app,
    AskRequest=AskRequest,
    prepare_ask=lambda req: _prepare_ask(req),
    run_ask=lambda req: _run_ask(req),
    ask_events=lambda req: _ask_events(req),
    interactive_hold=lambda: _interactive_gpu_hold(),
    search_files=lambda **kwargs: search(**kwargs),
    launch_chat=lambda payload: _launch_chat_via_agent(payload),
    file_text=lambda path: _office_file_text(path),
)

from deep_thinking import recover_after_restart as _recover_deep_thinking  # noqa: E402

_recover_deep_thinking()
