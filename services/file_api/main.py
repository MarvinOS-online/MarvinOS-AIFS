from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.responses import Response

# Prefer on-disk common over a stale venv site-packages copy.
_COMMON_ROOT = Path(__file__).resolve().parents[1] / "common"
if _COMMON_ROOT.is_dir():
    sys.path.insert(0, str(_COMMON_ROOT))

from marvinos_common.access import (
    AccessPrincipal,
    get_current_principal,
    principal_is_admin,
    reset_current_principal,
    set_current_principal,
    user_can_read_path,
)
from marvinos_common.config import get_settings
from marvinos_common.db import FSIRepository, utc_now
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
from marvinos_common.ollama_client import OllamaClient
from marvinos_common.util import setup_logging

settings = get_settings()
settings.ensure_dirs()
log = setup_logging(settings.logs_dir, "file_api")
repo = FSIRepository(settings.db_path)
# Native/CPU hosts often need long windows for RAG embed + rank + answer.
ollama = OllamaClient(
    settings.ollama_base_url,
    timeout=600.0,
    role="text",
    priority="interactive",
)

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
        "/system/logs",
        "/system/drive-health",
    }:
        return False
    return True


def _path_requires_admin(path: str) -> bool:
    """Host-management routes that must not be callable by arbitrary local users."""
    if path.startswith("/ops/"):
        return True
    return path in {
        "/system/ops-insights",
        "/system/logs",
        "/system/drive-health",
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
    try:
        if (
            settings.enforce_user_access
            and principal is None
            and request.method.upper() != "OPTIONS"
            and _path_requires_identity(request.url.path)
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


class RebuildRequest(BaseModel):
    mode: Literal["fsi", "rag", "both"] = "fsi"


class IndexingPauseRequest(BaseModel):
    paused: bool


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
        "experience",
        "experiences",
        "background",
        "resume",
        "resumes",
        "cv",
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


def _context_covers_question(context: str, question: str) -> bool:
    """True when the kept context is about this question (follow-ups), not a new topic.

    A question with no subject of its own ("tell me more") may keep the context. One that
    names a subject ("the American Revolution") must find it in the kept context.
    """
    tokens = [t.lower() for t in _subject_tokens(question) if len(t) > 2]
    if not tokens:
        return True
    haystack = (context or "").lower()
    return any(t in haystack for t in tokens)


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


def _filename_query_boost(query: str, filename: str) -> float:
    """Fraction of subject tokens that appear in the filename."""
    tokens = _subject_tokens(query) or _query_content_tokens(query)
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
    tokens = _subject_tokens(query)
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
    tokens = _subject_tokens(query) or _query_content_tokens(query)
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

    tokens = _subject_tokens(query) or _query_content_tokens(query)
    if not tokens:
        return False
    return _query_matches_fact_subjects_keywords(tokens, hit.fact_card)


def _person_doc_rank_key(hit: SearchHit, query: str) -> tuple:
    """Lower is better: docs/resumes mentioning the subject beat media noise."""
    subject = _subject_tokens(query)
    media_q = bool(_media_content_types_for_query(query))
    person_q = len(subject) >= 2 and not media_q
    ct = (hit.content_type or "").lower()
    resume = _looks_like_resume_file(hit)
    is_doc = ct == "document" or resume
    is_text = ct == "text"
    is_media = ct in {"audio", "video", "image"}
    fact_hit = _fact_card_subject_hit(hit, query)
    mentions = fact_hit or _mentions_query_subject(hit, query)
    strong_name = _is_strong_filename_hit(hit, query) if media_q else False
    return (
        0 if (person_q and fact_hit and resume) else 1,
        0 if (person_q and fact_hit and is_doc) else 1,
        0 if (person_q and fact_hit) else 1,
        0 if strong_name else 1,
        0 if (person_q and is_doc and mentions) else 1,
        0 if (person_q and mentions) else 1,
        1 if (person_q and is_media) else 0,
        1 if (person_q and is_text and not resume) else 0,
        -(_filename_query_boost(query, hit.filename or "") if media_q else 0.0),
        _recency_lower_better(hit),
    )


def _sort_filesystem_hits(hits: list[SearchHit], query: str) -> None:
    hits.sort(
        key=lambda h: (
            *_person_doc_rank_key(h, query),
            h.fts_score if h.fts_score is not None else 999.0,
        )
    )


def _sort_both_hits(hits: list[SearchHit], query: str) -> None:
    """Prefer strong filename / subject docs, then RAG strength, then FTS."""
    hits.sort(
        key=lambda h: (
            *_person_doc_rank_key(h, query),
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
    return (
        dual * 2.0
        + float(hit.rag_score or 0.0)
        + _filename_query_boost(query, hit.filename or "")
        + resume_boost
        + doc_boost
        + (0.5 if hit.relevance_score else 0.0)
        + float(hit.relevance_score or 0.0) * 0.25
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


def _both_mode_selected(
    pool: list[SearchHit],
    query: str,
    *,
    ranker_selected: list[str] | None = None,
    per_channel: int = 2,
    limit: int = 4,
) -> list[str]:
    """
    Gather many subject-matching documents for Ask.
    Prefer strong filename hits and document types; avoid code when person subject exists.
    Media queries (pictures / songs / videos) stay on matching content types.
    """
    from marvinos_common.yaml_doc import looks_like_resume_doc, looks_like_vendor_doc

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
            non_vendor = [
                h
                for h in ranked_pool
                if not looks_like_vendor_doc(h.filename, h.path)
                and h.path not in {r.path for r in resumes}
            ]
            vendors = [
                h for h in ranked_pool if looks_like_vendor_doc(h.filename, h.path)
            ]
            if resumes or non_vendor:
                ranked_pool = resumes + non_vendor + vendors

    # Person/topic: strong = fact-card subjects/keywords (≥90% fuzzy).
    # Media: strong = filename token coverage.
    if media_types:
        strong = [h for h in ranked_pool if _is_strong_filename_hit(h, query)]
    elif len(subject) >= 2:
        strong = [
            h
            for h in ranked_pool
            if _fact_card_subject_hit(h, query)
            and not _looks_like_code_file(h)
            and (h.content_type or "").lower() not in {"audio", "video", "image"}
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
                elif _looks_like_resume_file(h) and _name_tokens_in_text(subject, body):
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
        ]
        if body_hits:
            body_hits.sort(
                key=lambda h: (
                    0 if _looks_like_resume_file(h) else 1,
                    0 if (h.content_type or "") in {"document", "text"} else 1,
                    -_supplement_score(h, query),
                )
            )
            chosen.extend(body_hits[: max(per_channel * 4, limit)])
        for h in _top_fsi_hits(ranked_pool, query, max(per_channel * 3, 8)):
            if h.path in {c.path for c in chosen}:
                continue
            if _mentions_query_subject(h, query) or _filename_query_boost(query, h.filename or "") > 0:
                if _looks_like_code_file(h) and len(subject) >= 2:
                    continue
                chosen.append(h)
        for h in _top_rag_hits(ranked_pool, max(per_channel * 2, 6)):
            if h.path in {c.path for c in chosen}:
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
        if _is_strong_filename_hit(hit, query) or _mentions_query_subject(hit, query):
            paths.append(path)
    return paths[:limit]


def _qdrant_search(query: str, limit: int) -> list[SearchHit]:
    if not settings.rag_enabled:
        return []
    try:
        vector = ollama.embed(settings.embedding_model, query)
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
                    r = client.post(
                        f"{ep.url}/collections/{col_name}/points/search",
                        headers=hdrs,
                        json={"vector": vector, "limit": fetch_limit, "with_payload": True},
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
                    for cand in repo.list_active_by_sha256(digest):
                        if _principal_may_read(cand.path):
                            rec = cand
                            break
                    if rec is None:
                        continue
                    path = rec.path
                else:
                    if not raw_path or not _principal_may_read(raw_path):
                        continue
                    rec = repo.get_by_path(raw_path)
                    if rec and getattr(rec, "hidden_duplicate", 0):
                        continue
                    path = raw_path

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
    path = next((p for p in candidates if p.is_file()), None)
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


def _compute_status_payload() -> dict[str, Any]:
    stats = repo.stats(vision_pipeline=bool(settings.vision_enabled))
    stats["rag_enabled"] = settings.rag_enabled
    stats["vision_enabled"] = settings.vision_enabled
    stats["scan_roots"] = [str(p) for p in settings.resolved_scan_roots()]
    stats["qdrant"] = _qdrant_status()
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
            return cached

    payload = _compute_status_payload()
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE["at"] = time.monotonic()
        _STATUS_CACHE["payload"] = payload
    return payload


def _desktop_agent_headers() -> dict[str, str]:
    headers: dict[str, str] = {}
    if _LOCAL_API_TOKEN:
        headers["X-MarvinOS-Token"] = _LOCAL_API_TOKEN
    return headers


@app.get("/system/load")
def system_load() -> dict[str, Any]:
    """Host CPU / RAM / GPU load via desktop agent (1s UI poll)."""
    try:
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(
                f"{settings.desktop_agent_url.rstrip('/')}/load",
                headers=_desktop_agent_headers(),
            )
            if resp.status_code == 200:
                data = resp.json()
                data["source"] = "desktop_agent"
                return data
            return {
                "source": "desktop_agent",
                "error": f"agent HTTP {resp.status_code}",
                "cpu_percent": None,
                "ram_used_gib": None,
                "ram_total_gib": None,
                "gpu": {"available": False},
            }
    except Exception as exc:
        return {
            "source": "desktop_agent",
            "error": str(exc)[:200],
            "cpu_percent": None,
            "ram_used_gib": None,
            "ram_total_gib": None,
            "gpu": {"available": False},
        }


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
    stats = repo.stats(vision_pipeline=bool(settings.vision_enabled))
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


# Attributes whose raw count means the disk is in trouble. Seagate packs some of
# these (command timeout is "8 8 8"); the leading integer is the count that matters.
_SMART_PROBLEM_ATTRS = {
    5: ("reallocated sectors", "failing"),
    10: ("spin retries", "warning"),
    183: ("runtime bad blocks", "failing"),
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
            "problems": [{"severity": "failing", "text": message}],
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
        if failed:
            problems.append(
                {
                    "severity": "failing",
                    "text": f"{label}: {row['raw']} ({failed})",
                }
            )
        elif count > 0:
            problems.append({"severity": severity, "text": f"{label}: {row['raw']}"})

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
                {"severity": "failing", "text": f"NVMe critical warning 0x{warning:02x}"}
            )
        if media:
            problems.append({"severity": "failing", "text": f"NVMe media errors: {media}"})
        if err_entries:
            problems.append(
                {"severity": "warning", "text": f"NVMe error log entries: {err_entries}"}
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
                }
            )
        if isinstance(used, int) and used >= 90:
            problems.append(
                {"severity": "warning", "text": f"NVMe life used: {used}%"}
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
            {"severity": "warning", "text": f"SMART error log: {error_count} entr{'y' if error_count == 1 else 'ies'}"}
        )
    self_test = _last_self_test(data)
    if self_test and "without error" not in self_test.lower() and "passed" not in self_test.lower():
        problems.append({"severity": "warning", "text": f"last self-test: {self_test}"})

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


def collect_drive_health() -> dict[str, Any]:
    """SMART health for every real disk. One stuck drive cannot stall the others."""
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
        drives.append(
            {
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
        )
    return {
        "generated_at": generated,
        "smartctl": smartctl_ok,
        "drives": drives,
    }


@app.get("/system/drive-health")
def drive_health() -> dict[str, Any]:
    """SMART assessment for every disk on this machine."""
    with _drive_health_lock:
        return collect_drive_health()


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


@app.get("/files/by-path")
def get_file_by_path(path: str = Query(...)) -> dict[str, Any]:
    rec = repo.get_by_path(path)
    if not rec:
        raise HTTPException(status_code=404, detail="Not found")
    _require_path_access(rec.path)
    return _enrich_file_record(rec)


@app.get("/files/{file_id}/text")
def get_file_text(file_id: int, max_chars: int = 20_000) -> dict[str, Any]:
    rec = repo.get_by_id(file_id)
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
) -> SearchResponse:
    return _run_search(
        q=q,
        mode=mode,
        limit=limit,
        rank=rank,
        build_context=build_context,
        force_rank=False,
        scope=scope,
    )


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
    user_prefix = f"/home/{user_clean}/" if user_clean else ""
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
                    if user_prefix and rec.path.startswith("/home/") and not rec.path.startswith(user_prefix):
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

    if mode in ("filesystem", "both"):
        # Oversample FTS so ACL / fuzzy subject-keyword filtering still fills the page.
        fts_pool = _search_fetch_pool(limit, oversample=True)
        for rec, score in repo.search_fts(
            keyword_q, limit=fts_pool, content_types=media_types
        ):
            fsi_hits.append(_hit_from_record(rec, sources=["fsi"], fts_score=score))
        # Filename matches only for explicit media queries (album/photo names).
        # Person/topic search is fact-card subjects/keywords only (no filename).
        if media_types:
            seen_paths = {h.path for h in fsi_hits}
            for rec in repo.search_filename_matches(
                keyword_q, limit=max(limit, 25), content_types=media_types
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
        rag_hits = _qdrant_search(embed_q, limit=rag_limit)
        if media_types:
            rag_hits = _filter_hits_by_media_types(rag_hits, media_types)
            # Qdrant only embeds text/docs; for rag-only, pull media via FTS
            # (fact cards / filenames). In "both", filesystem branch already did FTS.
            if mode == "rag":
                seen_paths = {h.path for h in rag_hits}
                fts_pool = _search_fetch_pool(limit, oversample=True)
                for rec, score in repo.search_fts(
                    keyword_q, limit=fts_pool, content_types=media_types
                ):
                    if rec.path in seen_paths:
                        continue
                    rag_hits.append(
                        _hit_from_record(rec, sources=["fsi", "rag"], fts_score=score)
                    )
                    seen_paths.add(rec.path)
                for rec in repo.search_filename_matches(
                    keyword_q, limit=max(limit, 25), content_types=media_types
                ):
                    if rec.path in seen_paths:
                        continue
                    rag_hits.append(_hit_from_record(rec, sources=["fsi", "rag"]))
                    seen_paths.add(rec.path)
                rag_hits = _filter_hits_for_user(rag_hits)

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
    candidates = _filter_hits_by_media_types(candidates, media_types)
    # Prefer filename matches before ranker / default FTS order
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
    merged_pool = list(candidates) if media_types else list(merged.values())
    if media_types:
        merged_pool = _filter_hits_by_media_types(merged_pool, media_types)

    should_rank = rank and candidates and (force_rank or mode == "both")
    # Ranker only inspects a small head; never POST tens of thousands of candidates.
    ranker_budget = 80
    if should_rank and len(candidates) > 2000 and not force_rank:
        log.info(
            "skipping ranker for large result set count=%s limit=%s",
            len(candidates),
            limit,
        )
        should_rank = False
    if should_rank:
        try:
            rank_slice = candidates[:ranker_budget]
            with httpx.Client(timeout=240.0) as client:
                payload = {
                    "user_query": ranking_query,
                    "candidates": [c.model_dump() for c in rank_slice],
                    "limit": min(limit, ranker_budget),
                }
                resp = client.post(f"{settings.ranker_url.rstrip('/')}/rank", json=payload)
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
    elif mode == "both":
        _sort_both_hits(candidates, ranking_query)

    if mode == "both":
        # Ask (force_rank) gathers many subject-matching docs; line-only context
        # keeps the prompt small even with 20+ sources.
        select_limit = (
            max(limit, 24)
            if force_rank
            else (4 if build_context else min(max(limit, 4), 6))
        )
        selected_paths = _both_mode_selected(
            merged_pool,
            ranking_query,
            ranker_selected=selected_paths,
            per_channel=2,
            limit=select_limit,
        )
        # Ensure selected docs stay visible in results even if ranker truncated them.
        by_path = {c.path: c for c in candidates}
        for path in selected_paths:
            if path not in by_path and path in merged:
                candidates.append(merged[path])
                by_path[path] = merged[path]
        # Selected / strong filename matches first, then remaining ranked order.
        selected_set = set(selected_paths)
        candidates.sort(
            key=lambda h: (
                0 if h.path in selected_set else 1,
                0 if _is_strong_filename_hit(h, ranking_query) else 1,
                -_filename_query_boost(ranking_query, h.filename or ""),
                -(h.relevance_score or 0.0),
                -(h.rag_score or 0.0),
                h.fts_score if h.fts_score is not None else 999.0,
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
    )


class AskHistoryTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1)


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1)
    mode: Literal["filesystem", "rag", "both"] = "both"
    limit: int = Field(12, ge=1, le=40)
    reuse_paths: list[str] = Field(default_factory=list)
    reuse_context: str = ""
    history: list[AskHistoryTurn] = Field(default_factory=list)
    search_again: bool = False
    # Desktop wake word / spoken name (e.g. hostname). Not a retrieval subject.
    assistant_name: str | None = None
    scope: Literal["local", "fleet"] = "local"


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


AskStepCallback = Callable[[dict[str, Any]], None]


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
    r"|\b(?:resume|cv|document|documents|file|files|folder|folders|pdf|photo|photos|picture|pictures|image|images|video|videos|music|song|songs)\b"
    r"|\bin\s+my\s+(?:files|documents|downloads|photos|folders)\b"
    r"|\bfrom\s+my\s+(?:disk|drive|computer|files)\b"
    r"|\bwhat(?:'s|\s+is)\s+in\b"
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
    r")",
    re.IGNORECASE,
)


def _is_health_intent(question: str) -> bool:
    return bool(_HEALTH_INTENT_RE.search(question or ""))


def _is_open_intent(question: str) -> bool:
    text = (question or "").strip()
    if not text or not _OPEN_INTENT_RE.search(text):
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
    if _is_health_intent(text) or _is_open_intent(text) or _is_fileish_intent(text):
        return False
    if _CASUAL_CHAT_RE.search(text):
        return True
    # Short chit-chat without a content interrogative → converse, don't search files.
    words = text.split()
    if len(words) <= 8 and not re.search(
        r"\b(?:who|what|where|when|why|how|summar(?:y|ize)|explain|list|about)\b",
        text,
        re.IGNORECASE,
    ):
        return True
    return False


def _chat_answer(
    req: AskRequest,
    *,
    assistant_name: str | None,
    identity: str,
    chat_history: str,
) -> AskResponse:
    name = assistant_name or "MarvinOS"
    system = (
        f"You are {name}, a friendly local desktop assistant for MarvinOS. "
        "You can chat casually, and you can also help with local files when asked. "
        "Do not invent contents of the user's files. If they ask about files, say you can search them. "
        "Keep answers concise and natural for spoken replies."
    )
    prompt = (
        f"{identity}"
        f"{chat_history}"
        f"User: {req.question}\n"
        f"{name}:"
    )
    answer = ollama.generate(
        settings.answer_model.strip() or settings.summary_model,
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
    """Newer documents sort higher (document_date, then modified_time)."""
    from marvinos_common.yaml_doc import fact_recency_key

    return fact_recency_key(hit.document_date, hit.modified_time)


def _recency_lower_better(hit: SearchHit) -> float:
    """Ascending sort key: newer docs get smaller (more negative) values."""
    doc, mod = _hit_recency_key(hit)
    best = doc or mod or ""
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
    waiting = int(idx.get("files_waiting") or idx.get("pending_jobs") or 0)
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
        limit=max(req.limit, 24),
        rank=True,
        build_context=False,
        force_rank=True,
        rank_query=search_q,
        semantic_q=search_q,
        scope=req.scope,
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


def _build_ask_context(question: str, search_result: SearchResponse) -> str:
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
    else:
        hits = hits[:16]
    # Newer documents first — updated facts fill the context budget first.
    hits = _sort_hits_newest_first(hits)
    search_result.selected_paths = [h.path for h in hits]

    # Prefer attributed lines (with resume location synthesis) over raw card dumps.
    from marvinos_common.yaml_doc import select_attributed_lines, strip_fact_card_chunks

    bits = []
    budget = 24_000
    used = 0
    subject = _subject_tokens(question)
    for hit in hits:
        raw_body = (hit.fact_card or hit.summary or "").strip()
        lines, yaml_rows = select_attributed_lines(
            raw_body,
            question,
            subject_tokens=subject,
            max_lines=40,
            max_chars=2_500,
            filename=hit.filename,
            path=hit.path,
        )
        if not yaml_rows:
            # Subject was asked but this card has nothing about them — omit.
            # (Do not dump Helms's whole resume because keywords mention Vincent.)
            if subject:
                continue
            body = strip_fact_card_chunks(raw_body, max_chars=2_500) if raw_body else ""
            if not body:
                body = (hit.summary or "(none)")[:800]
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
                    "max_chars": 24_000,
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


def _ask_events(req: AskRequest) -> Iterator[dict[str, Any]]:
    """Yield NDJSON-ready Ask progress events, ending with result or error."""
    from marvinos_common.db import _fts_tokens
    from marvinos_common.prompts import PromptLoader

    prompts = PromptLoader(settings.prompts_dir)
    assistant_name = (req.assistant_name or "").strip() or None
    name_tokens = _assistant_name_tokens(assistant_name)
    question_for_retrieval = _strip_assistant_name(req.question, assistant_name) or req.question
    fts_tokens = [
        t
        for t in _fts_tokens(question_for_retrieval)
        if t not in _PRONOUN_WORDS and t not in _INTENT_WORDS and t not in name_tokens
    ]
    subject = [
        t
        for t in _effective_subject_tokens(question_for_retrieval, req.history)
        if t not in name_tokens
    ]
    # Prefer subject-focused retrieval for person/topic questions so intent words
    # like "skills" don't drown filename matches in FTS OR scoring.
    if subject:
        retrieval_query = " ".join(subject)
    elif fts_tokens:
        retrieval_query = " ".join(fts_tokens)
    else:
        # Last resort: if this is a pronoun follow-up, recover query from history.
        hist_subj = _subjects_from_history(req.history)
        retrieval_query = (
            " ".join(hist_subj) if hist_subj else question_for_retrieval.strip()
        )
    if assistant_name:
        identity = (
            f'Your spoken name is "{assistant_name}". '
            "When the user includes that name in a question (at the start or end), "
            "they are addressing you — treat it as a vocative, not as a person, "
            "filename, or search topic unless the source context clearly says otherwise.\n"
        )
    else:
        identity = ""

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
    reuse_paths = [p for p in (req.reuse_paths or []) if p]
    sticky_context = (req.reuse_context or "").strip()
    # Sticky assembled context wins until the user clears it or checks Search again.
    use_sticky_context = (
        bool(sticky_context)
        and not req.search_again
        and _context_covers_question(sticky_context, question_for_retrieval)
    )
    reused = bool(reuse_paths) and not req.search_again
    if (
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
    ):
        reused = True
    if use_sticky_context:
        reused = True

    try:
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
        else:
            yield {
                "type": "status",
                "step": "search",
                "label": "Searching files…",
                "mode": req.mode,
            }
            search_result = _run_search(
                q=retrieval_query,
                mode=req.mode,
                limit=max(req.limit, 24),
                rank=True,
                build_context=False,
                force_rank=True,
                rank_query=question_for_retrieval,
                semantic_q=question_for_retrieval,
                scope=req.scope,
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

        if use_sticky_context:
            context = sticky_context[:24_000]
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
                try:
                    with httpx.Client(timeout=120.0) as client:
                        resp = client.post(
                            f"{settings.context_builder_url.rstrip('/')}/build",
                            json={
                                "user_query": req.question,
                                "paths": selected,
                                "max_chars": 24_000,
                                "include_excerpts": False,
                                "select_yaml_parts": True,
                                "lines_only": True,
                                "subject_tokens": subject,
                                "max_lines_per_doc": 40,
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

            context = _build_ask_context(req.question, search_result)
            # Hard ceiling — answer model cannot use 100k+ char dumps.
            if len(context) > 24_000:
                context = context[:24_000]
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

        yield {
            "type": "status",
            "step": "answer",
            "label": "Generating answer…",
            "context_chars": len(context),
        }

        answer = ollama.generate(
            settings.answer_model.strip() or settings.summary_model,
            prompt,
            options={"temperature": 0.2, "num_predict": 1024},
        ).strip()
        if not answer:
            answer = "I could not generate an answer from the available files."
        from marvinos_common.ask_grounding import ask_citations, verify_ask_grounding

        answer, grounded = verify_ask_grounding(
            answer,
            context or "",
            selected_paths=selected,
        )
        citations = ask_citations(selected)

        log.info(
            f"ask retrieval_query={retrieval_query!r} mode={req.mode} "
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


@app.post("/ask", response_model=AskResponse)
def ask(req: AskRequest) -> AskResponse:
    """Search → rank/select → assemble context → grounded LLM answer."""
    return _run_ask(req)


@app.post("/ask/stream")
def ask_stream(req: AskRequest) -> StreamingResponse:
    """NDJSON progress stream for Ask UI status steps, then a final result event."""

    def events() -> Iterator[bytes]:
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

    log.info("ollama GPUs applied units=%s indexers=%s", units, indexer_units)
    return {
        "status": "applied",
        "output": (proc.stdout or "").strip()[-2000:],
        "ollama_units": units,
        "indexer_units": indexer_units,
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


@app.get("/ops/failed-queue")
def get_failed_queue(limit: int = Query(500, ge=1, le=2000)) -> dict[str, Any]:
    """List failed jobs and error file rows so users can inspect and selectively retry them."""
    return repo.list_failed_queue(limit=limit)


@app.post("/ops/failed-queue/reprocess")
def reprocess_failed_queue(req: FailedQueueReprocessRequest) -> dict[str, Any]:
    """Requeue selected failed items (or all failed items) for immediate retry."""
    if not req.all and not req.items:
        raise HTTPException(status_code=400, detail="Provide items or set all=true")
    result = repo.requeue_failed_items(
        items=[it.model_dump() for it in req.items],
        all_failed=bool(req.all),
    )
    return {"status": "requeued", **result}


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
    """Outgoing links (hosts whose GPUs this host can use) with live reachability."""
    from concurrent.futures import ThreadPoolExecutor

    links = peer_links.load_links()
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
    state = _load_peers_state()
    peers_out = []
    for pid, rec in (state.get("peers") or {}).items():
        if not isinstance(rec, dict):
            continue
        peers_out.append(
            {
                "peer_id": pid,
                "name": str(rec.get("name") or pid),
                "client_hostname": str(rec.get("client_hostname") or ""),
                "collection": str(rec.get("collection") or ""),
                "created_at": str(rec.get("created_at") or ""),
                "last_seen": str(rec.get("last_seen") or ""),
                "revoked": bool(rec.get("revoked")),
            }
        )
    peers_out.sort(key=lambda x: (x["revoked"], x["name"].lower()))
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
        "peers": peers_out,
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
    role: Literal["thick", "thin"] = "thin"
    host: str = ""
    port: int = 8443
    ttl: int = 600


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
        "role": req.role,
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
    if req.role == "thick":
        cmd = (
            f"sudo marvinos-peer fleet join {join_url} --code {code} "
            f"--role thick --url https://<joining-host>:8443{fp_arg}"
        )
    else:
        cmd = f"sudo marvinos-peer fleet join {join_url} --code {code} --role thin{fp_arg}"
    return {
        "ok": True,
        "code": code,
        "role": req.role,
        "provider": join_url,
        "command": cmd,
        "cert_sha256": fp,
        "ttl": ttl,
    }


@app.post("/ops/fleet/join")
def ops_fleet_join(req: FleetJoinOpsRequest) -> dict[str, Any]:
    import socket
    from marvinos_common import fleet_roster
    from marvinos_common.peer_trust import (
        PeerTrustError,
        assert_join_target_allowed,
        tofu_pq_ssl_context,
        trust_env_lines,
    )

    provider = req.provider.strip().rstrip("/")
    if not provider:
        raise HTTPException(status_code=400, detail="Provider host or URL required")
    if not provider.startswith("http://") and not provider.startswith("https://"):
        provider = f"https://{provider}:8443"
    try:
        provider = assert_join_target_allowed(provider)
    except PeerTrustError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    code = req.code.strip().upper()
    if not code:
        raise HTTPException(status_code=400, detail="Invite code required")

    mode = (_read_env_key(Path("/etc/marvinos/system.env"), "MARVINOS_MODE") or "full").strip().lower()
    role = (req.role or ("thin" if mode == "thin" else "thick")).strip().lower()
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

    try:
        tofu_ctx = tofu_pq_ssl_context(
            provider,
            expected_sha256=req.fingerprint,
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


@app.post("/ops/peer/allow")
def ops_peer_allow(req: PeerAllowRequest) -> dict[str, Any]:
    import hashlib
    import secrets
    import socket
    import ssl

    state = _load_peers_state()
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    p1 = "".join(secrets.choice(alphabet) for _ in range(4))
    p2 = "".join(secrets.choice(alphabet) for _ in range(4))
    code = f"MVO-{p1}-{p2}"
    peer_id = secrets.token_hex(6)
    ttl = max(60, min(3600, int(req.ttl or 600)))
    name = (req.name or "").strip() or f"peer-{peer_id[:6]}"
    state.setdefault("pair_codes", {})[code] = {
        "name": name,
        "peer_id": peer_id,
        "created_at": utc_now(),
        "expires_ts": time.time() + ttl,
    }
    _save_peers_state(state)

    host = (req.host or "").strip() or socket.getfqdn() or socket.gethostname()
    port = max(1, min(65535, int(req.port or 8443)))
    provider_url = f"https://{host}:{port}"
    fp = ""
    cert_path = Path(os.environ.get("MARVINOS_PEER_TLS_CERT", "/etc/marvinos/peer-tls/cert.pem"))
    if cert_path.is_file():
        try:
            der = ssl.PEM_cert_to_DER_cert(cert_path.read_text(encoding="utf-8"))
            fp = hashlib.sha256(der).hexdigest()
        except Exception:
            pass
    return {
        "code": code,
        "name": name,
        "peer_id": peer_id,
        "ttl": ttl,
        "provider_url": provider_url,
        "cert_sha256": fp,
        "join_command": (
            f"sudo marvinos-peer join {provider_url} --code {code}"
            + (f" --fingerprint {fp}" if fp else "")
        ),
    }


@app.post("/ops/peer/join")
def ops_peer_join(req: PeerJoinRequest) -> dict[str, Any]:
    import socket

    from marvinos_common.peer_trust import (
        PeerTrustError,
        assert_join_target_allowed,
        pin_provider_ca,
        tofu_pq_ssl_context,
        trust_env_lines,
    )

    provider = (req.provider or "").strip().rstrip("/")
    code = (req.code or "").strip().upper()
    if not provider or not code:
        raise HTTPException(status_code=400, detail="Provider URL/host and pairing code required")
    if not provider.startswith("http://") and not provider.startswith("https://"):
        provider = f"https://{provider}:8443"
    try:
        provider = assert_join_target_allowed(provider)
    except PeerTrustError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        tofu_ctx = tofu_pq_ssl_context(
            provider,
            expected_sha256=req.fingerprint,
            require_fingerprint=not bool(req.trust_first_use),
        )
    except PeerTrustError as exc:
        raise HTTPException(status_code=502, detail=f"Pairing refused for {provider}: {exc}") from exc

    try:
        with httpx.Client(verify=tofu_ctx, timeout=20.0) as client:
            resp = client.post(
                f"{provider}/peer/pair",
                json={"code": code, "client_hostname": socket.gethostname()},
            )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach provider {provider}: {exc}") from exc
    if resp.status_code != 200:
        raise HTTPException(
            status_code=resp.status_code,
            detail=f"Pairing rejected ({resp.status_code}): {resp.text[:300]}",
        )
    data = resp.json()
    token = str(data["token"])
    collection = str(data["collection"])
    peer_id = str(data["peer_id"])
    prov_host = str(data.get("provider_hostname") or provider)

    peer_env = Path(os.environ.get("MARVINOS_PEER_ENV", "/etc/marvinos/peer.env"))
    peer_env.parent.mkdir(parents=True, exist_ok=True)
    mode = (
        _read_env_key(Path("/etc/marvinos/system.env"), "MARVINOS_MODE") or "full"
    ).strip().lower()
    thin = mode == "thin"
    ollama_url = f"{provider}/peer/ollama"

    # Every pairing is a link (own token) so this host can use any number of other
    # hosts' GPUs. peer.env keeps only the primary provider: for a thin client the one
    # serving Qdrant/Whisper/TTS; for a full host the first pairing (legacy compat).
    primary = (thin and not req.gpu_only) or (not thin and not peer_env.is_file())
    peer_links.upsert_link(
        url=provider,
        token=token,
        peer_id=peer_id,
        name=prov_host,
        collection=collection,
        cert_sha256=str(data.get("cert_sha256") or ""),
        use_gpu=True,
    )
    if primary:
        from marvinos_common import secrets_store

        header = [
            f"# Paired with {prov_host} ({provider}) at {utc_now()}",
            f"MARVINOS_PEER_ID={peer_id}",
            f"MARVINOS_PEER_URL={provider}",
        ]
        extra: list[str] = []
        if thin:
            extra.extend(
                [
                    f"OLLAMA_BASE_URL={ollama_url}",
                    f"QDRANT_URI={provider}/peer/qdrant",
                    f"QDRANT_COLLECTION={collection}",
                    f"MARVINOS_WHISPER_URL={provider}/peer/whisper",
                    f"MARVINOS_TTS_URL={provider}/peer/tts",
                ]
            )
            # Provider uses a self-signed cert: pin it (fingerprint from the pairing response).
            try:
                ca_path, _fp = pin_provider_ca(provider, data.get("cert_sha256"))
            except PeerTrustError as exc:
                raise HTTPException(status_code=502, detail=f"Pairing aborted: {exc}") from exc
            extra.extend(trust_env_lines(ca_path))
        else:
            extra.extend(
                [
                    f"# Full mode: local GPU kept; peer Ollama available at {ollama_url}",
                    f"MARVINOS_PEER_OLLAMA_URL={ollama_url}",
                    f"MARVINOS_PEER_COLLECTION={collection}",
                ]
            )
        secrets_store.write_peer_env(
            peer_env, header_lines=header, token=token, extra_lines=extra
        )
        try:
            import grp

            os.chown(peer_env, 0, grp.getgrnam("marvinos").gr_gid)
        except Exception:
            pass
    # The peer's Ollama reaches services via peer-links.json; drop any older manual
    # ollama_endpoints.json copy so "unlink" fully removes it.
    try:
        peer_links.purge_manual_endpoint(provider, settings.config_dir)
    except Exception:
        pass

    # Restart background workers asynchronously so this HTTP response returns cleanly.
    def _restart_later() -> None:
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

    threading.Thread(target=_restart_later, daemon=True).start()
    return {
        "status": "paired",
        "peer_id": peer_id,
        "provider_hostname": prov_host,
        "provider_url": provider,
        "collection": collection,
        "mode": mode,
        "ollama_routing": "thin-via-provider" if (thin and primary) else "gpu-link",
        "primary": primary,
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
    """Forget an outgoing link: stop using that host's GPUs."""
    target = (req.target or "").strip()
    link = next((x for x in peer_links.load_links() if peer_links._match(x, target)), None)
    if link is None or not peer_links.remove_link(target):
        raise HTTPException(status_code=404, detail=f"No link matching '{target}'")
    try:
        peer_links.purge_manual_endpoint(link["url"], settings.config_dir)
    except Exception:
        pass
    _restart_peer_dependents_later()
    return {"status": "unlinked", "name": link.get("name"), "url": link["url"]}


@app.post("/ops/peer/revoke")
def ops_peer_revoke(req: PeerRevokeRequest) -> dict[str, Any]:
    target = (req.target or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="Peer name or peer_id required")
    state = _load_peers_state()
    peers = state.get("peers") or {}
    matched = 0
    for pid, rec in peers.items():
        if isinstance(rec, dict) and (pid == target or rec.get("name") == target):
            rec["revoked"] = True
            matched += 1
    if not matched:
        raise HTTPException(status_code=404, detail=f"No peer matching '{target}'")
    _save_peers_state(state)
    return {"status": "revoked", "target": target, "count": matched}


@app.get("/ops/exclusions")
def ops_get_exclusions() -> dict[str, Any]:
    """Read excluded directory paths (same file as desktop Directory setup)."""
    ex_file = settings.config_dir / "exclusions.json"
    paths: list[str] = []
    if ex_file.is_file():
        try:
            data = json.loads(ex_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("paths"), list):
                paths = [str(x).strip() for x in data["paths"] if str(x).strip()]
        except Exception:
            pass
    return {"paths": paths, "config_file": str(ex_file)}


@app.post("/ops/exclusions")
def ops_save_exclusions(req: ExclusionsUpdateRequest) -> dict[str, Any]:
    """Save excluded directory paths and optionally restart indexers."""
    ex_file = settings.config_dir / "exclusions.json"
    data: dict[str, Any] = {}
    if ex_file.is_file():
        try:
            loaded = json.loads(ex_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
            elif isinstance(loaded, list):
                data = {"exclude": loaded}
        except Exception:
            data = {}
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in req.paths:
        val = str(raw).strip()
        if not val:
            continue
        if val != "/":
            val = val.rstrip("/")
        if val not in seen:
            seen.add(val)
            cleaned.append(val)
    data["paths"] = cleaned
    if "exclude" not in data or not isinstance(data.get("exclude"), list):
        data["exclude"] = [
            ".git", ".cache", "__pycache__", "node_modules", ".venv", "venv",
            "target", ".local", ".npm", ".cargo", "MarvinOS_Data",
        ]
    ex_file.parent.mkdir(parents=True, exist_ok=True)
    ex_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        ex_file.chmod(0o660)
    except OSError:
        pass
    units: dict[str, str] = {}
    if req.restart_indexers:
        units = _systemctl_indexer_units("restart")
    return {"status": "saved", "paths": cleaned, "count": len(cleaned), "units": units}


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
    return {"status": "saved", "endpoints": ep_payload, "applied": applied}


@app.post("/open")
def open_file(req: OpenFileRequest) -> dict[str, Any]:
    """Proxy open request to host desktop agent (same-origin for HTTPS UI)."""
    from marvinos_common.config import host_path_to_container

    rec = repo.get_by_path(req.path)
    if not rec:
        mapped = host_path_to_container(req.path, settings)
        rec = repo.get_by_path(str(mapped))
    if not rec:
        raise HTTPException(status_code=404, detail="File not in index")
    _require_path_access(rec.path)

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


@app.get("/config/public")
def public_config() -> dict[str, Any]:
    return {
        "desktop_agent_url": settings.desktop_agent_url,
        "search_modes": ["filesystem", "rag", "both"],
        "rag_enabled": settings.rag_enabled,
        "ask_enabled": True,
        "enforce_user_access": bool(settings.enforce_user_access),
    }
