"""Host-local Chat API: sessions, grounded turns, search, and Chat launch.

The GTK Chat window does not need to be running. File API owns conversation
state for the calling desktop user. Launching the Chat window is optional.
"""

from __future__ import annotations

import contextvars
import json
import queue
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Literal

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

import chat_models
import deep_models
import deep_thinking as dt
import generator_chat
import generator_client
import office_api
import office_chat
from marvinos_common import gpu_session
from marvinos_common.access import get_current_principal

_COPY_FILENAME_RE = re.compile(
    r" \(\d+\)(?=\.[^.]+$)|(?: - copy| copy)(?=\.[^.]+$)",
    re.IGNORECASE,
)
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_MAX_HISTORY_FOR_MODEL = 16
_MAX_QUESTION = 8000
_MAX_LAUNCH_TEXT = 4000
_DEFAULT_SESSIONS_DIR = "/var/lib/marvinos/chat-sessions"
_NEW_CONVERSATION_TITLE = "New conversation"
_ALL_RESULTS_LIMIT = 10_000_000
_RESULT_NOUNS = (
    r"file|files|result|results|hit|hits|match|matches|"
    r"picture|pictures|photo|photos|image|images|pic|pics|"
    r"folder|folders"
)
_SHOW_ALL_RE = re.compile(
    r"(?:"
    r"\b(?:show|see|list|open|display|give|find)\b.{0,80}\b(?:all|every)\b.{0,32}"
    rf"\b(?:{_RESULT_NOUNS})\b"
    r"|"
    r"\b(?:folder|folders)\b.{0,40}\b(?:all|every)\b.{0,32}"
    rf"\b(?:{_RESULT_NOUNS})\b"
    r"|"
    r"\b(?:all|every)\b.{0,16}\b(?:file|files|result|results|picture|pictures|"
    r"photo|photos|image|images)\b.{0,28}"
    r"\b(?:return(?:ed)?|found|search|hit|hits)\b"
    r"|"
    r"\b(?:all|every)\s+(?:of\s+)?(?:the\s+)?(?:files|pictures|photos|images)\b"
    r"|"
    r"\b(?:override|skip|ignore|without|turn off|disable)\b.{0,24}\b(?:rank|ranker|ranking)\b"
    r")",
    re.IGNORECASE,
)
_SHOW_RESULTS_RE = re.compile(
    r"(?:"
    r"\b(?:see|show|open|display)\b.{0,24}\b(?:the\s+)?results(?:\s+folder)?\b"
    r"|"
    r"\bopen (?:the )?results folder\b"
    r"|"
    r"\bshow me (?:the )?(?:search )?results\b"
    r"|"
    r"\b(?:open|show|see|display)\b.{0,40}\b(?:a |the )?folder\b.{0,40}"
    r"\b(?:pictures?|photos?|images?|files?|results?)\b"
    r"|"
    r"\b(?:show|see|display)\b.{0,24}\b(?:pictures?|photos?|images?)\b"
    r")",
    re.IGNORECASE,
)
_SHOW_FILLER_RE = re.compile(
    r"\b(?:please|can you|could you|would you|i want to|i'd like to|let me|"
    r"me|my|you|the|from|that|this|those|these|search|returned|found|for me|"
    r"has|have|are|on|of|for|up|a|an|hey|can|could|would|here|that's|local|"
    r"contain|contains|containing)\b",
    re.IGNORECASE,
)
_SHOW_PLACE_RE = re.compile(
    r"\b(?:on\s+)?(?:my\s+)?(?:file\s+system|filesystem|computer|disk|drive)\b",
    re.IGNORECASE,
)
_SHOW_MEDIA_RE = re.compile(
    r"\b(pictures?|photos?|images?|pics?)\b",
    re.IGNORECASE,
)

_LOCK = threading.Lock()
_SESSIONS: dict[str, dict[str, Any]] = {}
_LOADED_UIDS: set[int] = set()
_RESUME_CHECKED: set[str] = set()


class ChatSessionCreate(BaseModel):
    restrict_path: str | None = None
    assistant_name: str | None = None
    mode: Literal["filesystem", "rag", "both", "web", "rag-web", "auto", "host-diagnosis"] = "auto"
    scope: Literal["local", "fleet"] = "local"
    chat_model: str | None = Field(default=None, max_length=300)


class ChatTurnRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=_MAX_QUESTION)
    mode: Literal["filesystem", "rag", "both", "web", "rag-web", "auto", "host-diagnosis"] | None = None
    scope: Literal["local", "fleet"] | None = None
    limit: int = Field(12, ge=1, le=40)
    search_again: bool = False
    assistant_name: str | None = None
    speaker_name: str | None = None
    restrict_path: str | None = None
    diagnose_unit: str | None = None
    retrieval_plan: dict[str, Any] | None = None
    session_id: str | None = None
    resume_prior: bool = True
    # None follows the conversation switch. False keeps this turn on the resident model.
    deep_thinking: bool | None = None


class ChatSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=_MAX_QUESTION)
    mode: Literal["filesystem", "rag", "both"] = "both"
    scope: Literal["local", "fleet"] = "local"
    limit: int = Field(25, ge=1, le=10_000_000)
    rank: bool = True
    build_context: bool = True
    restrict_path: str | None = None
    session_id: str | None = None
    # Files Search can return every hit. show_all skips ranking and the
    # enormous-hit follow-up so Chat can list the same full set.
    show_all: bool = False
    narrow: bool = True


class ChatUtteranceRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=_MAX_QUESTION)


class ChatToolsRequest(BaseModel):
    deep_thinking: bool
    model: str | None = Field(default=None, max_length=300)


class ChatModelRequest(BaseModel):
    # Empty returns the conversation to the default Chat model.
    model: str = Field(default="", max_length=300)


class DeepThinkingRequest(BaseModel):
    prompt: str = Field(default="", max_length=dt.MAX_PROMPT)
    model: str | None = Field(default=None, max_length=300)
    reasoning_effort: str = dt.DEFAULT_EFFORT
    confirm: bool | None = None


class DeepModelsRequest(BaseModel):
    models: list[str] = Field(default_factory=list, max_length=20)


class FleetDeepThinkingRequest(BaseModel):
    model: str = Field(..., min_length=1, max_length=300)
    messages: list[dict[str, str]] = Field(..., min_length=1, max_length=64)
    reasoning_effort: str = dt.DEFAULT_EFFORT


class ChatLaunchRequest(BaseModel):
    ask_path: str | None = None
    diagnose_unit: str | None = None
    train_voice: bool = False
    question: str | None = Field(default=None, max_length=_MAX_LAUNCH_TEXT)


def citation_filename(name: str) -> str:
    return _COPY_FILENAME_RE.sub("", (name or "").strip())


def _filename_mentioned(blob: str, name: str) -> bool:
    if not name:
        return False
    return bool(
        re.search(rf"(?:^|[^\w.-]){re.escape(name)}(?=$|[^\w.-])", blob, re.IGNORECASE)
    )


def filenames_in_text(text: str, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    blob = text or ""
    ranked = sorted(
        [row for row in sources if row.get("filename") and row.get("path")],
        key=lambda row: len(str(row.get("filename"))),
        reverse=True,
    )
    hits: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    exact_names: set[str] = set()
    for src in ranked:
        name = str(src["filename"])
        path = str(src["path"])
        if path in seen_paths:
            continue
        if _filename_mentioned(blob, name):
            seen_paths.add(path)
            exact_names.add(name.lower())
            hits.append(src)
    for src in ranked:
        name = str(src["filename"])
        path = str(src["path"])
        if path in seen_paths:
            continue
        cited = citation_filename(name)
        if (
            cited
            and cited.lower() != name.lower()
            and cited.lower() not in exact_names
            and _filename_mentioned(blob, cited)
        ):
            seen_paths.add(path)
            hits.append(src)

    def appear_at(src: dict[str, Any]) -> int:
        name = str(src.get("filename") or "")
        positions = [
            match.start()
            for candidate in (name, citation_filename(name))
            if candidate
            for match in [
                re.search(
                    rf"(?:^|[^\w.-]){re.escape(candidate)}(?=$|[^\w.-])",
                    blob,
                    re.IGNORECASE,
                )
            ]
            if match
        ]
        return min(positions) if positions else 10**9

    hits.sort(key=appear_at)
    return hits


def selected_sources(data: dict[str, Any]) -> list[dict[str, Any]]:
    results = data.get("results") or []
    chosen = set(data.get("selected_paths") or [])
    used = [row for row in results if isinstance(row, dict) and (row.get("path") in chosen or row.get("selected"))]
    if not used:
        used = [row for row in results[:5] if isinstance(row, dict)]
    return [{**row, "selected": True} for row in used]


_IRRELEVANT_SOURCE_RE = re.compile(
    r"does not contain|doesn't contain|did not contain|do not contain|"
    r"no relevant|not relevant|nothing relevant|contains no|"
    r"no information about|unrelated|irrelevant",
    re.IGNORECASE,
)


def _source_is_website(src: dict[str, Any]) -> bool:
    for key in ("path", "host_path", "url"):
        value = str(src.get(key) or "").strip()
        if value.startswith(("http://", "https://")):
            return True
    return False


def _source_labels(src: dict[str, Any]) -> list[str]:
    labels: list[str] = []
    for key in ("filename", "title", "path", "url", "host_path"):
        value = str(src.get(key) or "").strip()
        if value and value not in labels:
            labels.append(value)
    path = str(src.get("path") or src.get("host_path") or src.get("url") or "").strip()
    if path.startswith(("http://", "https://")):
        host = path.split("://", 1)[-1].split("/", 1)[0].lower()
        if host.startswith("www."):
            host = host[4:]
        if host and host not in labels:
            labels.append(host)
        publisher = host.split(".")[0]
        if publisher and publisher not in labels:
            labels.append(publisher)
    elif path:
        name = Path(path).name
        if name and name not in labels:
            labels.append(name)
    return labels


def _normalize_mention(text: str) -> str:
    cleaned = (text or "").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", cleaned).strip().lower()


def _label_spans(answer: str, labels: list[str]) -> list[tuple[int, int]]:
    blob = _normalize_mention(answer)
    spans: list[tuple[int, int]] = []
    for label in labels:
        needle = _normalize_mention(label)
        if len(needle) < 4:
            continue
        start = 0
        while True:
            index = blob.find(needle, start)
            if index < 0:
                break
            spans.append((index, index + len(needle)))
            start = index + len(needle)
    spans.sort()
    return spans


def source_ruled_irrelevant(answer: str, src: dict[str, Any], sources: list[dict[str, Any]]) -> bool:
    """True when the answer names this source and says it has no relevant information."""
    spans = _label_spans(answer, _source_labels(src))
    if not spans:
        return False
    other_starts = []
    own = set(_source_labels(src))
    for other in sources:
        if other is src:
            continue
        for label in _source_labels(other):
            if label in own:
                continue
            other_starts.extend(start for start, _end in _label_spans(answer, [label]))
    other_starts.sort()
    for start, end in spans:
        stop = start + 320
        for other in other_starts:
            if other > start:
                stop = min(stop, other)
                break
        window = _normalize_mention(answer)[start:stop]
        if _IRRELEVANT_SOURCE_RE.search(window):
            return True
    return False


def _source_mentioned(answer: str, src: dict[str, Any]) -> bool:
    return bool(_label_spans(answer, _source_labels(src)))


def results_intent(question: str) -> str | None:
    text = " ".join((question or "").split())
    if not text:
        return None
    if _SHOW_ALL_RE.search(text):
        return "show_all"
    if _SHOW_RESULTS_RE.search(text):
        return "show_results"
    return None


def leftover_results_query(question: str) -> str:
    text = _SHOW_ALL_RE.sub(" ", question or "")
    text = _SHOW_RESULTS_RE.sub(" ", text)
    text = _SHOW_PLACE_RE.sub(" ", text)
    text = _SHOW_FILLER_RE.sub(" ", text)
    leftover = " ".join(
        tok for tok in text.split() if re.search(r"[A-Za-z0-9]", tok)
        and tok.strip(" .,!?:;'\"") not in {"s"}
    ).strip(" .,!?:;")
    media = _SHOW_MEDIA_RE.search(question or "")
    if leftover and media and media.group(1).lower() not in leftover.lower().split():
        leftover = f"{media.group(1).lower()} {leftover}".strip()
    return leftover


def _remember_search(session: dict[str, Any] | None, turn: ChatTurnRequest | None = None, **fields: Any) -> None:
    if session is None:
        return
    query = str(fields.get("query") or (turn.question if turn is not None else "") or "").strip()
    if not query or results_intent(query):
        return
    session["last_search"] = {
        "query": query,
        "mode": (
            mode
            if (mode := str(fields.get("mode") or (turn.mode if turn is not None else "") or session.get("mode") or "both"))
            in {"filesystem", "rag", "both"}
            else "both"
        ),
        "scope": str(fields.get("scope") or (turn.scope if turn is not None else "") or session.get("scope") or "local"),
        "restrict_path": fields.get("restrict_path", turn.restrict_path if turn is not None else session.get("restrict_path")),
        "rank": bool(fields.get("rank", True)),
        "limit": int(fields.get("limit") or (turn.limit if turn is not None else 12) or 12),
    }
    session["updated_at"] = _now()
    _save_session(session)


def _results_turn(
    session: dict[str, Any] | None,
    turn: ChatTurnRequest,
    intent: str,
    search_files: Callable[..., Any],
) -> dict[str, Any]:
    query = last_search_query(session, turn.question)
    if not query:
        return {
            "question": turn.question.strip(),
            "mode": turn.mode or "both",
            "answer": "Tell me what to search for first, then I can show every file from that search.",
            "selected_paths": [],
            "results": [],
            "context_chars": 0,
            "assembled_context": "",
            "local_intent": intent,
            "grounded": True,
        }
    last = (session or {}).get("last_search") if session is not None else None
    last = last if isinstance(last, dict) else {}
    leftover = leftover_results_query(turn.question)
    if leftover:
        mode = str(turn.mode or "both")
    else:
        mode = str(last.get("mode") or turn.mode or "both")
    if mode not in {"filesystem", "rag", "both"}:
        mode = "both"
    scope = str(turn.scope or last.get("scope") or (session or {}).get("scope") or "local")
    restrict_path = turn.restrict_path
    if restrict_path is None:
        restrict_path = last.get("restrict_path")
        if restrict_path is None and session is not None:
            restrict_path = session.get("restrict_path")
    show_all = intent == "show_all"
    rank = False if show_all else bool(last.get("rank", True))
    limit = _ALL_RESULTS_LIMIT if show_all else int(last.get("limit") or _ALL_RESULTS_LIMIT)
    result = search_files(
        q=query,
        mode=mode,
        limit=limit,
        rank=rank,
        build_context=False,
        scope=scope,
        restrict_path=restrict_path,
    )
    if session is not None:
        _remember_search(
            session,
            turn,
            query=query,
            mode=mode,
            scope=scope,
            restrict_path=restrict_path,
            rank=rank,
            limit=limit,
        )
    payload = result.model_dump() if hasattr(result, "model_dump") else dict(result)
    rows = [row for row in (payload.get("results") or []) if isinstance(row, dict)]
    if session is not None:
        office_chat.remember_hits(session, rows)
    count = len(rows)
    if show_all:
        answer = (
            f"Here are all {count} file{'s' if count != 1 else ''} from that search."
            if count
            else "That search did not return any files."
        )
    else:
        answer = (
            f"Here {'are' if count != 1 else 'is'} {count} search result{'s' if count != 1 else ''}."
            if count
            else "That search did not return any files."
        )
    return {
        "question": turn.question.strip(),
        "mode": payload.get("mode") or mode,
        "answer": answer,
        "selected_paths": [str(row.get("path") or "") for row in rows if row.get("path")],
        "results": rows,
        "context_chars": 0,
        "assembled_context": "",
        "local_intent": intent,
        "grounded": True,
        "retrieval_query": query,
        "match_count": int(payload.get("match_count") or payload.get("candidate_count") or count),
    }


def last_search_query(session: dict[str, Any] | None, question: str = "") -> str:
    leftover = leftover_results_query(question)
    stored = ""
    if session is not None:
        last = session.get("last_search") or {}
        if isinstance(last, dict):
            stored = str(last.get("query") or "").strip()
        if not stored:
            for turn in reversed(list(session.get("history") or [])):
                if str(turn.get("role") or "") != "user":
                    continue
                prior = str(turn.get("content") or "").strip()
                if prior and results_intent(prior) is None:
                    stored = prior
                    break
    if leftover and len(leftover) >= 2:
        return leftover
    if stored:
        return stored
    return ""


def chat_sources(data: dict[str, Any]) -> list[dict[str, Any]]:
    intent = str(data.get("local_intent") or "")
    if intent in {"show_all", "show_results"}:
        return []
    if intent in {"office", "generate"}:
        return selected_sources(data) if data.get("results") else []
    answer = str(data.get("answer") or "")
    used = selected_sources(data)
    kept = [row for row in used if not source_ruled_irrelevant(answer, row, used)]
    mentioned = [row for row in kept if _source_mentioned(answer, row)]
    websites = [row for row in kept if _source_is_website(row)]
    if mentioned or websites:
        chosen: list[dict[str, Any]] = []
        seen: set[str] = set()
        mentioned_paths = {str(row.get("path") or "") for row in mentioned}
        for row in kept:
            path = str(row.get("path") or "")
            if path in seen:
                continue
            if path in mentioned_paths or _source_is_website(row):
                seen.add(path)
                chosen.append(row)
        return chosen
    named = filenames_in_text(answer, kept)
    return named or kept


def drop_source_context(context: str, sources: list[dict[str, Any]]) -> str:
    """Remove packed sections for sources that should not be reused."""
    text = context or ""
    if not text or not sources:
        return text
    markers: list[tuple[int, str]] = []
    for match in re.finditer(r"(?m)^(?:### Source: |Web source: ).*$", text):
        markers.append((match.start(), match.group(0)))
    if not markers:
        return text
    drop_labels: set[str] = set()
    for src in sources:
        for key in ("filename", "title"):
            value = _normalize_mention(str(src.get(key) or ""))
            if value:
                drop_labels.add(value)
        path = str(src.get("path") or src.get("host_path") or "").strip()
        if path and not path.startswith(("http://", "https://")):
            name = _normalize_mention(Path(path).name)
            if name:
                drop_labels.add(name)
    pieces: list[str] = []
    if markers[0][0] > 0:
        pieces.append(text[: markers[0][0]])
    for index, (start, header) in enumerate(markers):
        end = markers[index + 1][0] if index + 1 < len(markers) else len(text)
        header_l = _normalize_mention(header.split(":", 1)[-1])
        if header_l and header_l in drop_labels:
            continue
        pieces.append(text[start:end])
    return "".join(pieces).strip()


def _model_history(history: list[Any]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for turn in history:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "")
        content = str(turn.get("content") or "")
        if role in {"user", "assistant"} and content:
            rows.append({"role": role, "content": content})
    return rows


def _now() -> float:
    return time.time()


def _require_user() -> Any:
    principal = get_current_principal()
    if principal is None:
        raise HTTPException(
            status_code=401,
            detail="OS user identity required (Unix-socket SO_PEERCRED, or PAM headers via the Web Console)",
        )
    return principal


def _sessions_root() -> Path:
    return Path(os.environ.get("MARVINOS_CHAT_SESSIONS_DIR") or _DEFAULT_SESSIONS_DIR)


def _session_path(uid: int, session_id: str) -> Path:
    if not _SESSION_ID_RE.match(session_id or ""):
        raise HTTPException(status_code=404, detail="Chat session not found")
    return _sessions_root() / str(int(uid)) / f"{session_id}.json"


def _fallback_session_title(row: dict[str, Any]) -> str:
    for turn in row.get("history") or []:
        if not isinstance(turn, dict) or turn.get("role") != "user":
            continue
        text = " ".join(str(turn.get("content") or "").split())
        if text:
            return text[:80]
    return _NEW_CONVERSATION_TITLE


def _session_title(row: dict[str, Any]) -> str:
    stored = " ".join(str(row.get("title") or "").split())
    if stored:
        return stored[:80]
    return _fallback_session_title(row)


def _message_text(payload: Any) -> str:
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, dict):
            return str(message.get("content") or "").strip()
        return str(payload.get("response") or payload.get("content") or "").strip()
    return str(payload or "").strip()


def _extract_json_object(text: str) -> dict[str, Any] | None:
    blob = (text or "").strip()
    if not blob:
        return None
    match = re.search(r"\{.*\}", blob, re.S)
    candidate = match.group(0) if match else blob
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def parse_session_title_reply(payload: Any) -> str:
    data = payload if isinstance(payload, dict) and "title" in payload else _extract_json_object(_message_text(payload))
    title = ""
    if isinstance(data, dict):
        title = str(data.get("title") or "")
    if not title:
        title = _message_text(payload)
    title = " ".join(title.replace('"', "").replace("'", "").split())
    return title[:80]


def parse_resume_reply(payload: Any) -> dict[str, Any]:
    data = payload if isinstance(payload, dict) and ("fresh" in payload or "session_id" in payload) else _extract_json_object(_message_text(payload))
    if not isinstance(data, dict):
        return {"fresh": True, "session_id": None}
    session_id = str(data.get("session_id") or "").strip() or None
    fresh = bool(data.get("fresh")) if "fresh" in data else not bool(session_id)
    if fresh:
        session_id = None
    return {"fresh": fresh, "session_id": session_id}


def _chat_model_text(messages: list[dict[str, str]], *, timeout: float = 45.0) -> str:
    try:
        from marvinos_common.token_engine import scheduled_chat

        reply = scheduled_chat(
            messages,
            role="text",
            priority="interactive",
            options={"temperature": 0.1, "num_predict": 120},
            timeout=timeout,
        )
        return _message_text(reply)
    except Exception:
        return ""


def _history_brief(row: dict[str, Any], *, limit: int = 6) -> str:
    lines: list[str] = []
    for turn in list(row.get("history") or [])[-limit:]:
        if not isinstance(turn, dict):
            continue
        role = str(turn.get("role") or "user")
        content = " ".join(str(turn.get("content") or "").split())
        if content:
            lines.append(f"{role}: {content[:220]}")
    return "\n".join(lines)


def _refresh_session_title(session: dict[str, Any]) -> None:
    history = [turn for turn in (session.get("history") or []) if isinstance(turn, dict)]
    if not history:
        session["title"] = _NEW_CONVERSATION_TITLE
        return
    transcript = _history_brief(session, limit=12)
    reply = _chat_model_text(
        [
            {
                "role": "system",
                "content": (
                    "Name this conversation so a person can recognize it later. "
                    "Use the whole discussion, not only the first question. "
                    "Return JSON only: {\"title\": \"short recognizable name\"}."
                ),
            },
            {"role": "user", "content": transcript},
        ]
    )
    title = parse_session_title_reply(reply)
    if title:
        session["title"] = title
        return
    stored = " ".join(str(session.get("title") or "").split())
    if stored and stored != _NEW_CONVERSATION_TITLE:
        return
    session["title"] = _fallback_session_title(session)


def _drop_empty_session(session: dict[str, Any]) -> None:
    if session.get("history"):
        return
    uid = int(session.get("uid") or -1)
    session_id = str(session.get("id") or "")
    if uid < 0 or not session_id:
        return
    with _LOCK:
        _SESSIONS.pop(session_id, None)
        _delete_session_file_locked(uid, session_id)


def _maybe_resume_prior_session(
    session: dict[str, Any] | None,
    question: str,
    *,
    resume_prior: bool,
) -> dict[str, Any] | None:
    if session is None or not resume_prior:
        return session
    if session.get("history") or session.get("deep_thinking"):
        return session
    uid = int(session.get("uid") or -1)
    current_id = str(session.get("id") or "")
    if current_id and current_id in _RESUME_CHECKED:
        return session
    if current_id:
        _RESUME_CHECKED.add(current_id)
    priors = [
        row
        for row in _list_session_rows(uid)
        if str(row.get("id") or "") != current_id and (row.get("history") or [])
    ]
    if not priors:
        return session
    catalog = []
    for row in priors[:20]:
        catalog.append(
            {
                "id": row["id"],
                "title": _session_title(row),
                "recent": _history_brief(row),
            }
        )
    reply = _chat_model_text(
        [
            {
                "role": "system",
                "content": (
                    "A new Chat utterance just arrived. Decide whether it continues one "
                    "earlier conversation. If the person asked to start fresh, ignore "
                    "earlier chats, or not use a previous conversation, set fresh true. "
                    "Otherwise, if one earlier conversation is clearly the same topic, "
                    "return that session id. If none match, set fresh true. "
                    'Return JSON only: {"fresh": true, "session_id": null} or '
                    '{"fresh": false, "session_id": "<id>"}.'
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"utterance": question, "past_conversations": catalog},
                    ensure_ascii=False,
                ),
            },
        ]
    )
    decision = parse_resume_reply(reply)
    match_id = str(decision.get("session_id") or "")
    if decision.get("fresh") or not match_id:
        return session
    allowed = {str(row.get("id") or "") for row in priors}
    if match_id not in allowed:
        return session
    resumed = _get_session(match_id, uid)
    if "chat_model" in session:
        resumed["chat_model"] = session["chat_model"]
    _RESUME_CHECKED.discard(current_id)
    _drop_empty_session(session)
    return resumed


def _list_session_rows(uid: int) -> list[dict[str, Any]]:
    with _LOCK:
        _load_uid_locked(int(uid))
        rows = [
            row
            for row in _SESSIONS.values()
            if int(row.get("uid") or -1) == int(uid)
        ]
    rows.sort(key=lambda row: float(row.get("updated_at") or 0), reverse=True)
    return rows


def _persist_session_locked(row: dict[str, Any]) -> None:
    uid = int(row.get("uid") or -1)
    session_id = str(row.get("id") or "")
    if uid < 0 or not _SESSION_ID_RE.match(session_id):
        return
    path = _session_path(uid, session_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        try:
            os.chmod(path, 0o640)
        except OSError:
            pass
    except OSError:
        pass


def _delete_session_file_locked(uid: int, session_id: str) -> None:
    try:
        _session_path(uid, session_id).unlink(missing_ok=True)
    except (OSError, HTTPException):
        pass


def _load_uid_locked(uid: int) -> None:
    if int(uid) in _LOADED_UIDS:
        return
    folder = _sessions_root() / str(int(uid))
    if folder.is_dir():
        for path in folder.glob("*.json"):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(row, dict):
                continue
            session_id = str(row.get("id") or "")
            if not _SESSION_ID_RE.match(session_id):
                continue
            if int(row.get("uid") or -1) != int(uid):
                continue
            _SESSIONS[session_id] = row
    _LOADED_UIDS.add(int(uid))


def reset_chat_sessions_for_tests() -> None:
    with _LOCK:
        _SESSIONS.clear()
        _LOADED_UIDS.clear()
        _RESUME_CHECKED.clear()


def _save_session(row: dict[str, Any]) -> None:
    with _LOCK:
        _SESSIONS[str(row["id"])] = row
        _persist_session_locked(row)


def _new_session(uid: int, body: ChatSessionCreate | None = None) -> dict[str, Any]:
    now = _now()
    req = body or ChatSessionCreate()
    session = {
        "id": uuid.uuid4().hex,
        "uid": int(uid),
        "history": [],
        "reuse_paths": [],
        "reuse_context": "",
        "restrict_path": (req.restrict_path or "").strip() or None,
        "assistant_name": (req.assistant_name or "").strip() or None,
        "mode": req.mode,
        "scope": req.scope,
        "diagnose_unit": None,
        "title": _NEW_CONVERSATION_TITLE,
        "created_at": now,
        "updated_at": now,
    }
    if req.chat_model is not None:
        session["chat_model"] = req.chat_model.strip()
    with _LOCK:
        _load_uid_locked(int(uid))
        _SESSIONS[session["id"]] = session
        _persist_session_locked(session)
    return session


def _get_session(session_id: str, uid: int) -> dict[str, Any]:
    with _LOCK:
        _load_uid_locked(int(uid))
        row = _SESSIONS.get(session_id)
        if row is None or int(row.get("uid") or -1) != int(uid):
            raise HTTPException(status_code=404, detail="Chat session not found")
        return row


def _public_session(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": _session_title(row),
        "history": list(row.get("history") or []),
        "reuse_paths": list(row.get("reuse_paths") or []),
        "reuse_context": row.get("reuse_context") or "",
        "restrict_path": row.get("restrict_path"),
        "assistant_name": row.get("assistant_name"),
        "mode": row.get("mode") or "auto",
        "scope": row.get("scope") or "local",
        "diagnose_unit": row.get("diagnose_unit"),
        "last_search": row.get("last_search") or None,
        "deep_thinking": bool(row.get("deep_thinking")),
        "deep_thinking_model": str(row.get("deep_thinking_model") or ""),
        "chat_model": str(row.get("chat_model") or ""),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _list_sessions(uid: int) -> list[dict[str, Any]]:
    with _LOCK:
        _load_uid_locked(int(uid))
        rows = [
            row
            for row in _SESSIONS.values()
            if int(row.get("uid") or -1) == int(uid)
        ]
    rows.sort(key=lambda row: float(row.get("updated_at") or 0), reverse=True)
    return [
        {
            "id": row["id"],
            "title": _session_title(row),
            "updated_at": row.get("updated_at"),
            "created_at": row.get("created_at"),
        }
        for row in rows
    ]


def _apply_turn_to_session(session: dict[str, Any], question: str, data: dict[str, Any]) -> None:
    answer = str(data.get("answer") or "")
    history = list(session.get("history") or [])
    history.append({"role": "user", "content": question})
    sources = chat_sources(data)
    assistant_turn: dict[str, Any] = {"role": "assistant", "content": answer or "(empty answer)"}
    if sources:
        assistant_turn["sources"] = sources
    if isinstance(data.get("office"), dict) and data["office"].get("files"):
        assistant_turn["office"] = data["office"]
    if isinstance(data.get("generated"), dict) and data["generated"].get("files"):
        assistant_turn["generated"] = data["generated"]
    if data.get("engine") == "magnitude":
        assistant_turn["engine"] = "magnitude"
        assistant_turn["model"] = str(data.get("model") or "")
    history.append(assistant_turn)
    session["history"] = history
    intent = str(data.get("local_intent") or "")
    if intent in {"health", "chat", "clarify"}:
        session["reuse_paths"] = []
        session["reuse_context"] = ""
    elif intent in {"show_all", "show_results", "office", "generate"}:
        pass
    else:
        kept_paths = [str(row.get("path") or "") for row in sources if row.get("path")]
        selected = [str(path) for path in (data.get("selected_paths") or []) if path]
        dropped = [
            row
            for row in selected_sources(data)
            if str(row.get("path") or "") not in set(kept_paths)
        ]
        session["reuse_paths"] = [path for path in selected if path in set(kept_paths)] or kept_paths
        session["reuse_context"] = drop_source_context(
            str(data.get("assembled_context") or data.get("context") or ""),
            dropped,
        )
        session["reuse_deep"] = data.get("engine") == "magnitude"
    session["updated_at"] = _now()
    _refresh_session_title(session)
    _save_session(session)


def _apply_clarify(session: dict[str, Any], question: str, clarify: str) -> None:
    history = list(session.get("history") or [])
    history.append({"role": "user", "content": question})
    history.append({"role": "assistant", "content": clarify})
    session["history"] = history
    session["reuse_paths"] = []
    session["reuse_context"] = ""
    session["updated_at"] = _now()
    _refresh_session_title(session)
    _save_session(session)


def _ask_request_from_turn(
    AskRequest: type,
    session: dict[str, Any] | None,
    turn: ChatTurnRequest,
    *,
    deep: bool = False,
) -> Any:
    search_again = bool(turn.search_again)
    history = list((session or {}).get("history") or [])
    reuse_paths = [] if search_again else list((session or {}).get("reuse_paths") or [])
    reuse_context = "" if search_again else str((session or {}).get("reuse_context") or "")
    reuse_deep = bool((session or {}).get("reuse_deep"))
    if deep and not reuse_deep:
        # Gather the wider deep-thinking set instead of the smaller normal one.
        reuse_paths, reuse_context = [], ""
    elif reuse_deep and not deep:
        reuse_paths, reuse_context = reuse_paths[:12], ""
    mode = turn.mode or (session or {}).get("mode") or "auto"
    diagnose_unit = turn.diagnose_unit
    if diagnose_unit:
        mode = "host-diagnosis"
    restrict_path = turn.restrict_path
    if restrict_path is None and session is not None:
        restrict_path = session.get("restrict_path")
    assistant_name = turn.assistant_name
    if not assistant_name and session is not None:
        assistant_name = session.get("assistant_name")
    if session is not None:
        if turn.restrict_path is not None:
            session["restrict_path"] = (turn.restrict_path or "").strip() or None
        if turn.assistant_name:
            session["assistant_name"] = turn.assistant_name
        if turn.mode:
            session["mode"] = turn.mode
        if turn.scope:
            session["scope"] = turn.scope
        session["diagnose_unit"] = diagnose_unit
        _save_session(session)
    req = AskRequest(
        question=turn.question.strip(),
        mode=mode,
        diagnose_unit=diagnose_unit,
        limit=turn.limit,
        reuse_paths=reuse_paths,
        reuse_context=reuse_context,
        history=_model_history(history)[-_MAX_HISTORY_FOR_MODEL:],
        search_again=search_again,
        assistant_name=assistant_name,
        speaker_name=turn.speaker_name,
        scope=turn.scope or (session or {}).get("scope") or "local",
        restrict_path=(restrict_path or None),
        retrieval_plan=turn.retrieval_plan,
    )
    chosen = str((session or {}).get("chat_model") or "")
    if chosen and not deep:
        try:
            available = {row["name"] for row in chat_models.chat_models()[0]}
        except Exception:
            available = set()
        if chosen in available:
            req._answer_model = chosen
    return req


def _enrich_result(data: dict[str, Any], session: dict[str, Any] | None) -> dict[str, Any]:
    payload = dict(data)
    sources = chat_sources(payload)
    payload["sources"] = sources
    kept = {str(row.get("path") or "") for row in sources if row.get("path")}
    selected = [str(path) for path in (payload.get("selected_paths") or []) if path]
    if selected:
        payload["selected_paths"] = [path for path in selected if path in kept]
    if session is not None:
        payload["session"] = _public_session(session)
        payload["session_id"] = session["id"]
    return payload


def _safe_launch_text(value: str | None, *, field: str) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    if "\x00" in text or "\n" in text or "\r" in text:
        raise HTTPException(status_code=400, detail=f"invalid {field}")
    return text


_DEEP_SKIP_INTENTS = {"health", "open", "clarify", "show_all", "show_results"}
_LOCAL_SKIP_RE = re.compile(
    r"^\s*(?:please\s+)?(?:open|play|launch|view)\b|\bhow are you\b|\bsystem status\b",
    re.IGNORECASE,
)


_DEEP_ON_RE = re.compile(
    r"^\s*(?:please\s+)?(?:turn on|enable|start|switch to|use)\s+deep[\s-]*think(?:ing)?(?:\s+mode)?[\s.!]*$",
    re.IGNORECASE,
)
_DEEP_OFF_RE = re.compile(
    r"^\s*(?:please\s+)?(?:turn off|disable|stop|exit|leave)\s+deep[\s-]*think(?:ing)?(?:\s+mode)?[\s.!]*$",
    re.IGNORECASE,
)


def _deep_switch_payload(session: dict[str, Any], question: str, state: str) -> dict[str, Any]:
    answer = (
        "Deep thinking is on for this conversation."
        if state == "on"
        else "Deep thinking is off for this conversation."
    )
    data = {
        "question": question,
        "mode": session.get("mode") or "auto",
        "answer": answer,
        "selected_paths": [],
        "results": [],
        "context_chars": 0,
        "assembled_context": "",
        "local_intent": "chat",
        "grounded": True,
    }
    _apply_turn_to_session(session, question, data)
    return _enrich_result(data, session)


def _deep_available(uid: int) -> bool:
    try:
        return bool(dt.fleet_models(uid))
    except Exception:
        return False


def _deep_setup_state() -> dict[str, Any]:
    try:
        supported = deep_models.supported()
    except Exception:
        supported = False
    return {
        "supported": supported,
        "needed": supported and not deep_models.configured(),
        "installing": deep_models.status()["state"] == "running",
    }


def _set_deep_thinking(session: dict[str, Any], enabled: bool, model: str | None = None) -> None:
    session["deep_thinking"] = bool(enabled)
    if model is not None:
        session["deep_thinking_model"] = model.strip()
    if not enabled:
        session.pop("deep_thinking_pending", None)
    session["updated_at"] = _now()
    _save_session(session)


def _suggest_deep_thinking(question: str) -> bool:
    reply = _chat_model_text(
        [
            {
                "role": "system",
                "content": (
                    "Decide whether this request is too complicated for a small 7B model and "
                    "deserves a slow, larger reasoning model. Simple lookups, greetings, and "
                    "ordinary questions do not. Return JSON only: {\"deep\": true} or {\"deep\": false}."
                ),
            },
            {"role": "user", "content": question[:4000]},
        ],
        timeout=20.0,
    )
    data = _extract_json_object(reply)
    return bool(data and data.get("deep") is True)


def _deep_turn_plan(session: dict[str, Any] | None, turn: ChatTurnRequest, *, preparing: bool) -> str:
    """Return 'deep', 'confirm', or '' and rewrite the turn after a confirmation reply."""
    if session is None or turn.diagnose_unit or turn.mode == "host-diagnosis":
        return ""
    question = turn.question.strip()
    uid = int(session.get("uid") or -1)
    decided = session.get("deep_thinking_decision")
    if isinstance(decided, dict) and decided.get("reply") == question:
        turn.question = str(decided.get("question") or question)
        if not preparing:
            session.pop("deep_thinking_decision", None)
            _save_session(session)
        if decided.get("switch"):
            return str(decided["switch"])
        return "deep" if decided.get("deep") and turn.deep_thinking is not False else ""
    if session.pop("deep_thinking_decision", None) is not None:
        _save_session(session)

    pending = session.pop("deep_thinking_pending", None)
    if isinstance(pending, dict) and pending.get("question"):
        answer = dt.parse_confirmation(question)
        history = list(session.get("history") or [])
        if answer is not None and history and history[-1].get("content") == dt.CONFIRM_QUESTION:
            # Drop the confirmation exchange so the original question is answered once.
            session["history"] = history[:-2]
            original = str(pending["question"])
            if answer:
                session["deep_thinking"] = True
            else:
                session["deep_thinking_declined"] = True
            if preparing:
                session["deep_thinking_decision"] = {"reply": question, "question": original, "deep": answer}
            session["updated_at"] = _now()
            _save_session(session)
            turn.question = original
            return "deep" if answer and turn.deep_thinking is not False else ""
        _save_session(session)

    switch = ""
    if _DEEP_OFF_RE.match(question) and session.get("deep_thinking"):
        switch = "off"
    elif _DEEP_ON_RE.match(question) and _deep_available(uid):
        switch = "on"
    if switch:
        if preparing:
            session["deep_thinking_decision"] = {"reply": question, "question": question, "switch": switch}
        _set_deep_thinking(session, switch == "on")
        return switch
    route = session.get("office_route")
    office = isinstance(route, dict) and route.get("question") == question and not route.get("skip")
    if turn.deep_thinking is False or (results_intent(question) and not office):
        return ""
    if office and not session.get("deep_thinking"):
        explicit = dt.explicit_request(question)
        if not explicit and (session.get("deep_thinking_declined") or not office_chat.is_multi_step(question)):
            return ""
        if not _deep_available(uid):
            return ""
        original = dt.strip_explicit_request(question) if explicit else question
        session["deep_thinking_pending"] = {"question": original}
        session["office_route"] = {**session["office_route"], "question": original}
        _apply_office_clarify(session, question, dt.CONFIRM_QUESTION)
        return "confirm"
    if office and session.get("deep_thinking"):
        if dt.explicit_request(question):
            session["office_route"] = {**route, "request": dt.strip_explicit_request(question)}
            _save_session(session)
        return "" if question.lower().rstrip(".!") == office_chat.TRACK_REPLY.lower() else "deep"
    if session.get("deep_thinking"):
        if dt.is_trivial(question) or _LOCAL_SKIP_RE.search(question):
            return ""
        if dt.explicit_request(question):
            turn.question = dt.strip_explicit_request(question)
        return "deep"
    explicit = dt.explicit_request(question)
    if not explicit:
        if session.get("deep_thinking_declined") or not dt.looks_hard(question):
            return ""
    if not _deep_available(uid):
        return ""
    if not explicit and not _suggest_deep_thinking(question):
        return ""
    original = dt.strip_explicit_request(question) if explicit else question
    session["deep_thinking_pending"] = {"question": original}
    _apply_clarify(session, question, dt.CONFIRM_QUESTION)
    return "confirm"


def _apply_office_clarify(session: dict[str, Any], question: str, clarify: str) -> None:
    """Ask back without dropping the search context the office job will use."""
    history = list(session.get("history") or [])
    history.append({"role": "user", "content": question})
    history.append({"role": "assistant", "content": clarify})
    session["history"] = history
    session["updated_at"] = _now()
    _save_session(session)


def _office_model(session: dict[str, Any]) -> str:
    return str(session.get("chat_model") or "")


def _office_chat(messages: list[dict[str, str]], num_predict: int, model: str = "") -> str:
    from marvinos_common.token_engine import scheduled_chat

    reply = scheduled_chat(
        messages,
        role="text",
        model=model,
        priority="interactive",
        options={"temperature": 0.1, "num_predict": num_predict,
                 **({"num_ctx": office_chat.PLAN_CTX} if num_predict > 500 else {})},
        timeout=240.0 if num_predict > 500 else 45.0,
    )
    return _message_text(reply)


def _generator_kind(session: dict[str, Any] | None, turn: ChatTurnRequest) -> str:
    if session is None or turn.diagnose_unit or turn.mode == "host-diagnosis":
        return ""
    return generator_chat.looks_like_generate(turn.question)


def _office_route(session: dict[str, Any] | None, turn: ChatTurnRequest) -> dict[str, Any] | None:
    """Load the office tools only for a turn that asks for office work."""
    if session is None or turn.diagnose_unit or turn.mode == "host-diagnosis":
        return None
    question = turn.question.strip()
    stored = session.get("office_route")
    decided = session.get("deep_thinking_decision")
    pending = session.get("deep_thinking_pending")
    if isinstance(stored, dict):
        if stored.get("question") == question:
            if stored.get("skip"):
                return None
            return stored
        for row in (decided, pending):
            if isinstance(row, dict) and row.get("question") == stored.get("question"):
                if row is decided and row.get("reply") == question:
                    return stored
                if row is pending and dt.parse_confirmation(question) is not None:
                    return stored
        session.pop("office_route", None)
        _save_session(session)
    follow = session.pop("office_followup", None)
    if isinstance(follow, dict) and follow.get("question"):
        _save_session(session)
        if len(question.split()) <= 30 and not re.match(r"^\s*(?:no|cancel|never ?mind|stop)\b", question, re.I):
            combined = f"{follow['question']}\n(User added: {question})"
            if not office_chat.looks_like_office(question, None):
                route = {**follow, "question": question, "request": combined, "followed": True}
                if route.get("source") != "file" and (office_chat.named_files(question) or
                                                      office_chat.explicit_paths(question, int(session.get("uid") or -1))):
                    route["source"] = "file"
                elif route.get("source") == "file":
                    route.update(query=question, file="")
                elif not office_chat.named_files(question):
                    route.update(source="search", query=question)
                session["office_route"] = route
                _save_session(session)
                return route
    if not office_chat.looks_like_office(question, session):
        return None
    if session.get("office_last_edit") and question.lower().rstrip(".!") == office_chat.TRACK_REPLY.lower():
        route = {"question": question, "actions": ["edit_document"], "source": "file", "query": "", "file": ""}
        session["office_route"] = route
        _save_session(session)
        return route
    actions = office_chat.available_actions()
    if not actions:
        return None
    uid = int(session.get("uid") or -1)
    files = office_chat.conversation_files(session, uid, question)
    model = _office_model(session)

    def ask(messages: list[dict[str, str]]) -> str:
        try:
            return _office_chat(messages, 200, model)
        except Exception:
            return ""

    decision = office_chat.route(question, session, actions, files, _history_brief(session, limit=4), ask)
    if decision is None:
        session["office_route"] = {"question": question, "skip": True}
        _save_session(session)
        return None
    route = {**decision, "question": question}
    session["office_route"] = route
    _save_session(session)
    return route


def _drop_skipped_office(session: dict[str, Any] | None) -> None:
    route = (session or {}).get("office_route")
    if session is not None and isinstance(route, dict) and route.get("skip"):
        session.pop("office_route", None)
        _save_session(session)


def _deep_confirm_payload(session: dict[str, Any], question: str) -> dict[str, Any]:
    pending = session.get("deep_thinking_pending") or {}
    return {
        "question": question,
        "mode": session.get("mode") or "auto",
        "answer": dt.CONFIRM_QUESTION,
        "selected_paths": [],
        "results": [],
        "context_chars": 0,
        "assembled_context": "",
        "local_intent": "clarify",
        "grounded": True,
        "tool_call": _deep_tool_call(session, str(pending.get("question") or question), confirm=True),
    }


def _deep_tool_call(session: dict[str, Any], prompt: str, *, confirm: bool = False) -> dict[str, Any]:
    arguments = {"prompt": prompt, "session_id": session["id"]}
    if session.get("deep_thinking_model"):
        arguments["model"] = session["deep_thinking_model"]
    event: dict[str, Any] = {"type": "tool_call", "name": dt.TOOL_NAME, "arguments": arguments}
    if confirm:
        event["confirm"] = True
    return event


def _ndjson(event: dict[str, Any]) -> bytes:
    return (json.dumps(event) + "\n").encode("utf-8")


def _stream_response(events: Iterator[bytes]) -> StreamingResponse:
    return StreamingResponse(
        events,
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _deep_http_error(exc: dt.DeepThinkingError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.detail)


def _deep_answer(
    session: dict[str, Any],
    prompt: str,
    *,
    model: str = "",
    effort: str = dt.DEFAULT_EFFORT,
    context: str = "",
    lease: str = "",
    status: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    messages = dt.build_messages(
        prompt,
        history=_model_history(list(session.get("history") or []))[-_MAX_HISTORY_FOR_MODEL:],
        context=context,
        assistant_name=str(session.get("assistant_name") or ""),
    )
    return dt.run_fleet(
        messages,
        model=model or str(session.get("deep_thinking_model") or ""),
        effort=effort,
        uid=int(session.get("uid") or -1),
        lease=lease,
        status=status,
    )


def _check_deep_request(session: dict[str, Any], req: DeepThinkingRequest) -> str:
    prompt = (req.prompt or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    if req.reasoning_effort not in dt.EFFORTS:
        raise HTTPException(status_code=400, detail=f"Unknown reasoning effort {req.reasoning_effort}")
    if req.confirm is False:
        raise HTTPException(status_code=409, detail="Deep thinking was not allowed for this turn")
    if not session.get("deep_thinking"):
        if session.get("deep_thinking_pending") and not req.confirm:
            raise HTTPException(status_code=409, detail="Deep thinking was not allowed for this turn")
        if not req.confirm:
            raise HTTPException(status_code=400, detail="Deep thinking is off for this conversation")
        session.pop("deep_thinking_pending", None)
        _set_deep_thinking(session, True)
    try:
        dt.fleet_preflight(req.model or str(session.get("deep_thinking_model") or ""), int(session.get("uid") or -1))
    except dt.DeepThinkingError as exc:
        raise _deep_http_error(exc) from exc
    if dt.busy():
        raise HTTPException(status_code=429, detail="Another deep-thinking request is already using the GPU")
    return prompt


def _run_deep_request(
    session: dict[str, Any],
    req: DeepThinkingRequest,
    prompt: str,
    lease: str,
    status: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    result = _deep_answer(
        session,
        prompt,
        model=req.model or "",
        effort=req.reasoning_effort,
        lease=lease,
        status=status,
    )
    token = gpu_session.bind_request_lease(lease)
    try:
        _apply_turn_to_session(session, prompt, {**result, "local_intent": "chat"})
    finally:
        gpu_session.reset_request_lease(token)
    return {**result, "session_id": session["id"], "session": _public_session(session)}


def _mcp_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _session_tools(session: dict[str, Any] | None) -> list[dict[str, Any]]:
    if session is None or not session.get("deep_thinking"):
        return []
    models = dt.fleet_models(int(session.get("uid") or -1))
    return [dt.tool_definition([str(row.get("name")) for row in models])]


def register_chat_routes(
    app: FastAPI,
    *,
    AskRequest: type,
    prepare_ask: Callable[[Any], Any],
    run_ask: Callable[[Any], Any],
    ask_events: Callable[[Any], Iterator[dict[str, Any]]],
    interactive_hold: Callable[[], Any],
    search_files: Callable[..., Any],
    launch_chat: Callable[[dict[str, Any]], dict[str, Any]],
    file_text: Callable[[str], str] | None = None,
) -> None:
    def _session_for(turn: ChatTurnRequest, uid: int, *, create: bool) -> dict[str, Any] | None:
        if turn.session_id:
            return _get_session(turn.session_id, uid)
        if create:
            return _new_session(
                uid,
                ChatSessionCreate(
                    restrict_path=turn.restrict_path,
                    assistant_name=turn.assistant_name,
                    mode=turn.mode or "auto",
                    scope=turn.scope or "local",
                ),
            )
        return None

    @app.get("/chat/health")
    def chat_health() -> dict[str, Any]:
        _require_user()
        return {"ok": True, "ask": True, "launch": True}

    @app.post("/chat/launch")
    def chat_launch(req: ChatLaunchRequest) -> dict[str, Any]:
        principal = _require_user()
        payload = {
            "uid": int(principal.uid),
            "ask_path": _safe_launch_text(req.ask_path, field="ask_path"),
            "diagnose_unit": _safe_launch_text(req.diagnose_unit, field="diagnose_unit"),
            "train_voice": bool(req.train_voice),
            "question": _safe_launch_text(req.question, field="question"),
        }
        return launch_chat(payload)

    @app.post("/chat/sessions")
    def chat_session_create(req: ChatSessionCreate | None = None) -> dict[str, Any]:
        principal = _require_user()
        session = _new_session(int(principal.uid), req)
        return _public_session(session)

    @app.get("/chat/sessions")
    def chat_session_list() -> dict[str, Any]:
        principal = _require_user()
        return {"sessions": _list_sessions(int(principal.uid))}

    @app.get("/chat/sessions/{session_id}")
    def chat_session_get(session_id: str) -> dict[str, Any]:
        principal = _require_user()
        return _public_session(_get_session(session_id, int(principal.uid)))

    @app.post("/chat/sessions/{session_id}/utterance")
    def chat_session_utterance(session_id: str, req: ChatUtteranceRequest) -> dict[str, Any]:
        principal = _require_user()
        session = _get_session(session_id, int(principal.uid))
        content = req.content.strip()
        if not content:
            raise HTTPException(status_code=400, detail="content is required")
        history = list(session.get("history") or [])
        history.append({"role": "user", "content": content})
        session["history"] = history
        session["updated_at"] = _now()
        _save_session(session)
        return _public_session(session)

    @app.post("/chat/sessions/{session_id}/clear")
    def chat_session_clear(session_id: str) -> dict[str, Any]:
        principal = _require_user()
        session = _get_session(session_id, int(principal.uid))
        session["history"] = []
        session["reuse_paths"] = []
        session["reuse_context"] = ""
        session["diagnose_unit"] = None
        session["last_search"] = None
        for key in ("deep_thinking", "deep_thinking_model", "deep_thinking_pending", "reuse_deep",
                    "deep_thinking_decision", "deep_thinking_declined", "office_route", "office_files",
                    "office_last_edit", "office_followup", "last_search_hits", "office_sources", "office_made"):
            session.pop(key, None)
        session["title"] = _NEW_CONVERSATION_TITLE
        session["updated_at"] = _now()
        _save_session(session)
        return _public_session(session)

    @app.delete("/chat/sessions/{session_id}")
    def chat_session_delete(session_id: str) -> dict[str, Any]:
        principal = _require_user()
        session = _get_session(session_id, int(principal.uid))
        with _LOCK:
            _SESSIONS.pop(session["id"], None)
            _delete_session_file_locked(int(principal.uid), session["id"])
        return {"ok": True, "id": session_id}

    def _prepare_turn(session: dict[str, Any] | None, turn: ChatTurnRequest) -> dict[str, Any]:
        session = _maybe_resume_prior_session(
            session, turn.question.strip(), resume_prior=bool(turn.resume_prior)
        )
        if session is not None:
            turn.session_id = str(session.get("id") or turn.session_id or "")
        with interactive_hold() if session is not None and office_chat.looks_like_office(turn.question, session) else nullcontext():
            office = _office_route(session, turn)
        kind = "" if office is not None else _generator_kind(session, turn)
        if kind and session is not None:
            labels = {"image": "I'll generate that image.", "music": "I'll generate that music.", "code": "I'll write that code."}
            return {
                "action": "local",
                "question": turn.question.strip(),
                "acknowledgment": labels.get(kind, "I'll generate that."),
                "clarify_question": "",
                "retrieval_plan": None,
                "local_intent": "generate",
                "session": _public_session(session),
                "session_id": session["id"],
            }
        deep = _deep_turn_plan(session, turn, preparing=True)
        if deep == "confirm" and session is not None:
            confirm = _deep_confirm_payload(session, turn.question.strip())
            return {
                "action": "clarify",
                "question": turn.question.strip(),
                "acknowledgment": "",
                "clarify_question": dt.CONFIRM_QUESTION,
                "retrieval_plan": None,
                "local_intent": "clarify",
                "tool_call": confirm["tool_call"],
                "session": _public_session(session),
                "session_id": session["id"],
            }
        if deep in {"on", "off"} and session is not None:
            return {
                "action": "local",
                "question": turn.question.strip(),
                "acknowledgment": f"Turning deep thinking {deep}.",
                "clarify_question": "",
                "retrieval_plan": None,
                "session": _public_session(session),
                "session_id": session["id"],
            }
        if office is not None and session is not None:
            payload = {
                "action": "search" if deep == "deep" else "local",
                "question": turn.question.strip(),
                "acknowledgment": dt.STATUS_START if deep == "deep" else "I'll work on that document.",
                "clarify_question": "",
                "retrieval_plan": None,
                "local_intent": "office",
                "session": _public_session(session),
                "session_id": session["id"],
            }
            if deep == "deep":
                payload.update(deep_thinking=True, tool_call=_deep_tool_call(session, turn.question.strip()))
            return payload
        if deep == "deep" and session is not None:
            req = _ask_request_from_turn(AskRequest, session, turn, deep=True)
            with interactive_hold():
                prepared = prepare_ask(req)
            payload = prepared.model_dump() if hasattr(prepared, "model_dump") else dict(prepared)
            payload.update(
                action="search",
                acknowledgment=dt.STATUS_START,
                clarify_question="",
                deep_thinking=True,
                tool_call=_deep_tool_call(session, turn.question.strip()),
                session=_public_session(session),
                session_id=session["id"],
            )
            return payload
        intent = results_intent(turn.question)
        if intent:
            payload = {
                "action": "chat",
                "acknowledgment": (
                    "I'll gather every file from that search."
                    if intent == "show_all"
                    else "I'll open the search results."
                ),
                "clarify_question": "",
                "retrieval_plan": None,
                "local_intent": intent,
            }
            if session is not None:
                payload["session"] = _public_session(session)
                payload["session_id"] = session["id"]
            return payload
        req = _ask_request_from_turn(AskRequest, session, turn)
        with interactive_hold():
            prepared = prepare_ask(req)
        payload = prepared.model_dump() if hasattr(prepared, "model_dump") else dict(prepared)
        if session is not None and str(payload.get("action") or "") == "clarify":
            clarify = str(payload.get("clarify_question") or "").strip() or (
                "What specifically should I look up?"
            )
            _apply_clarify(session, turn.question.strip(), clarify)
            payload["session"] = _public_session(session)
            payload["session_id"] = session["id"]
        elif session is not None:
            payload["session"] = _public_session(session)
            payload["session_id"] = session["id"]
        return payload

    def _deep_turn_events(
        session: dict[str, Any], turn: ChatTurnRequest, lease: str
    ) -> Iterator[dict[str, Any]]:
        question = turn.question.strip()
        uid = int(session.get("uid") or -1)
        try:
            dt.fleet_preflight(str(session.get("deep_thinking_model") or ""), uid)
        except dt.DeepThinkingError as exc:
            yield {"type": "error", "detail": exc.detail, "status": exc.status}
            return
        if dt.busy():
            yield {"type": "error", "detail": "Another deep-thinking request is already using the GPU", "status": 429}
            return
        yield _deep_tool_call(session, question)
        req = _ask_request_from_turn(AskRequest, session, turn, deep=True)
        req._defer_answer = True
        gathered: dict[str, Any] | None = None
        try:
            with interactive_hold():
                for event in ask_events(req):
                    kind = event.get("type")
                    if kind == "result" and isinstance(event.get("data"), dict):
                        gathered = dict(event["data"])
                    elif kind == "error":
                        gathered = None
                        break
                    elif event.get("step") != "answer" and event.get("label") != "Need a clearer question…":
                        yield event
        except HTTPException as exc:
            yield {"type": "error", "detail": str(exc.detail), "status": exc.status_code}
            return
        if gathered is None:
            gathered = {"question": question, "mode": turn.mode or "auto", "local_intent": "chat"}
        if str(gathered.get("local_intent") or "") in _DEEP_SKIP_INTENTS:
            _apply_turn_to_session(session, question, gathered)
            yield {"type": "result", "data": _enrich_result(gathered, session)}
            return
        prompt = str(gathered.get("question") or question)
        context = str(gathered.get("assembled_context") or "")
        if not gathered.get("selected_paths") and not gathered.get("results"):
            context = ""

        def work(status: Callable[[str], None]) -> dict[str, Any]:
            result = _deep_answer(session, prompt, context=context, lease=lease, status=status)
            data = {**gathered, **result, "answer_model": result["model"], "grounded": True}
            token = gpu_session.bind_request_lease(lease)
            try:
                _remember_search(session, turn)
                _apply_turn_to_session(session, question, data)
            finally:
                gpu_session.reset_request_lease(token)
            return _enrich_result(data, session)

        yield from dt.stream_handoff(work)

    def _generator_events(session: dict[str, Any], turn: ChatTurnRequest, kind: str) -> Iterator[dict[str, Any]]:
        question = turn.question.strip()
        uid = int(session.get("uid") or -1)
        model = _office_model(session)
        events: queue.Queue[dict[str, Any]] = queue.Queue()
        ctx = contextvars.copy_context()

        def status(text: str) -> None:
            events.put({"type": "status", "step": "generate", "label": text})

        def ask(messages: list[dict[str, str]]) -> str:
            with interactive_hold():
                return _office_chat(messages, 400, model)

        def work() -> None:
            try:
                if gpu_session.active():
                    raise generator_client.GeneratorError(429, "The GPU is reserved by another app")
                data = generator_chat.run_turn(uid, question, kind, ask=ask, status=status)
                data = {
                    "question": question,
                    "mode": turn.mode or session.get("mode") or "auto",
                    "context_chars": 0,
                    "assembled_context": "",
                    **data,
                }
                _apply_turn_to_session(session, question, data)
                events.put({"type": "result", "data": _enrich_result(data, session)})
            except generator_client.GeneratorError as exc:
                events.put({"type": "error", "detail": exc.detail, "status": exc.status})
            except Exception as exc:
                events.put({"type": "error", "detail": str(exc) or "Generation failed", "status": 502})

        threading.Thread(target=ctx.run, args=(work,), daemon=True, name="generator-chat").start()
        last = {"type": "status", "step": "generate", "label": "Starting the generator…"}
        while True:
            try:
                event = events.get(timeout=15)
            except queue.Empty:
                yield {**last, "keepalive": True}
                continue
            if event.get("type") == "status":
                last = event
            yield event
            if event.get("type") in {"result", "error"}:
                return

    def _office_turn_events(
        session: dict[str, Any], turn: ChatTurnRequest, route: dict[str, Any], deep: bool, lease: str
    ) -> Iterator[dict[str, Any]]:
        question = turn.question.strip()
        request = str(route.get("request") or question)
        uid = int(session.get("uid") or -1)
        session.pop("office_route", None)
        _save_session(session)
        if deep:
            try:
                dt.fleet_preflight(str(session.get("deep_thinking_model") or ""), uid)
            except dt.DeepThinkingError as exc:
                yield {"type": "error", "detail": exc.detail, "status": exc.status}
                return
            if dt.busy():
                yield {"type": "error", "detail": "Another deep-thinking request is already using the GPU", "status": 429}
                return
            yield _deep_tool_call(session, question)
        mode = turn.mode or session.get("mode") or "auto"
        scope = turn.scope or session.get("scope") or "local"
        restrict_path = turn.restrict_path if turn.restrict_path is not None else session.get("restrict_path")
        model = _office_model(session)
        events: queue.Queue[dict[str, Any]] = queue.Queue()
        ctx = contextvars.copy_context()

        def status(text: str) -> None:
            events.put(office_chat.status_event(text))

        def resident(messages: list[dict[str, str]], num_predict: int) -> str:
            with interactive_hold():
                return _office_chat(messages, num_predict, model)

        def deep_ask(messages: list[dict[str, str]]) -> dict[str, Any]:
            return dt.run_fleet(
                messages,
                model=str(session.get("deep_thinking_model") or ""),
                uid=uid,
                lease=lease,
                status=lambda text: events.put(dt.status_event(text)),
            )

        def search(q: str, limit: int, build: bool) -> dict[str, Any]:
            last = session.get("last_search") if isinstance(session.get("last_search"), dict) else {}
            smode = str(last.get("mode") or "both") if last.get("query") == q else "both"
            with interactive_hold():
                res = search_files(q=q, mode=smode, limit=limit, rank=limit <= 24, build_context=build,
                                   scope=scope, restrict_path=restrict_path or None)
            return res.model_dump() if hasattr(res, "model_dump") else dict(res)

        def gather(q: str) -> dict[str, Any]:
            # Reports read local files first. The web is a fallback, and only when
            # this turn is allowed to use it.
            local_mode = "filesystem" if mode == "filesystem" else "rag" if mode == "rag" else "both"
            with interactive_hold():
                res = search_files(q=q, mode=local_mode, limit=40, rank=True, build_context=False,
                                   scope=scope, restrict_path=restrict_path or None)
            found = res.model_dump() if hasattr(res, "model_dump") else dict(res)
            rows = [r for r in found.get("results") or [] if isinstance(r, dict)]
            picked = office_chat.pick_sources(rows, [str(p) for p in found.get("selected_paths") or []], 60, q)
            found = {"results": picked or rows, "selected_paths": [str(r.get("path")) for r in (picked or rows)],
                     "assembled_context": "", "searched_web": False}
            allow_web = mode in {"auto", "web", "rag-web"}
            if mode != "web" and office_chat.local_enough(found["results"], q, file_text):
                return found
            if not allow_web:
                return found
            try:
                from main import _web_hits_and_context
                with interactive_hold():
                    web_hits, web_context = _web_hits_and_context(q, deep=deep)
            except Exception:
                return found
            web_rows = [h.model_dump() if hasattr(h, "model_dump") else dict(h) for h in web_hits]
            if not web_rows and not web_context:
                return found
            found["results"] = [*found["results"], *web_rows]
            found["selected_paths"] = [*found["selected_paths"], *[str(r.get("path")) for r in web_rows]]
            found["assembled_context"] = web_context
            found["searched_web"] = True
            return found

        def clean(text: str, limit: int) -> str:
            with interactive_hold():
                return office_chat.sanitize(text, limit)

        def work() -> None:
            token = gpu_session.bind_request_lease(lease)
            try:
                data = office_chat.run_turn(
                    session, request, route, deep=deep,
                    history=_model_history(list(session.get("history") or []))[-_MAX_HISTORY_FOR_MODEL:],
                    resident=resident, deep_ask=deep_ask, search=search, gather=gather,
                    status=status, staging=office_api, clean=clean, file_text=file_text,
                )
                followup = data.pop("office_followup", False)
                if followup and not route.get("followed"):
                    session["office_followup"] = {**route, "question": request}
                data = {"question": question, "mode": mode, "context_chars": 0, "assembled_context": "",
                        "local_intent": "office", "grounded": True, **data}
                if data.get("model"):
                    data["answer_model"] = data["model"]
                _apply_turn_to_session(session, question, data)
                events.put({"type": "result", "data": _enrich_result(data, session)})
            except dt.DeepThinkingError as exc:
                events.put({"type": "error", "detail": exc.detail, "status": exc.status, "restored": exc.restored})
            except HTTPException as exc:
                events.put({"type": "error", "detail": str(exc.detail), "status": exc.status_code})
            except office_chat.OfficeError as exc:
                events.put({"type": "error", "detail": exc.detail, "status": exc.status})
            except Exception as exc:
                events.put({"type": "error", "detail": str(exc) or "The office request failed",
                            "status": int(getattr(exc, "status", 0) or 502)})
            finally:
                gpu_session.reset_request_lease(token)

        threading.Thread(target=ctx.run, args=(work,), daemon=True, name="office-chat").start()
        last = office_chat.status_event("Working on the document…")
        while True:
            try:
                event = events.get(timeout=15)
            except queue.Empty:
                yield {**last, "keepalive": True}
                continue
            if event.get("type") == "status":
                last = event
            yield event
            if event.get("type") in {"result", "error"}:
                return

    def _run_turn(session: dict[str, Any] | None, turn: ChatTurnRequest) -> dict[str, Any]:
        session = _maybe_resume_prior_session(
            session, turn.question.strip(), resume_prior=bool(turn.resume_prior)
        )
        if session is not None:
            turn.session_id = str(session.get("id") or turn.session_id or "")
        with interactive_hold() if session is not None and office_chat.looks_like_office(turn.question, session) else nullcontext():
            office = _office_route(session, turn)
        deep = _deep_turn_plan(session, turn, preparing=False)
        _drop_skipped_office(session)
        if deep == "confirm" and session is not None:
            return _enrich_result(_deep_confirm_payload(session, turn.question.strip()), session)
        if deep in {"on", "off"} and session is not None:
            return _deep_switch_payload(session, turn.question.strip(), deep)
        if office is not None and session is not None:
            route = session.get("office_route") or office
            for event in _office_turn_events(session, turn, route, deep == "deep", gpu_session.current_request_lease()):
                if event.get("type") == "result":
                    return event["data"]
                if event.get("type") == "error":
                    raise HTTPException(status_code=int(event.get("status") or 502), detail=event.get("detail"))
            raise HTTPException(status_code=502, detail="The office request produced no result")
        kind = "" if office is not None else _generator_kind(session, turn)
        if kind and session is not None:
            for event in _generator_events(session, turn, kind):
                if event.get("type") == "result":
                    return event["data"]
                if event.get("type") == "error":
                    raise HTTPException(status_code=int(event.get("status") or 502), detail=event.get("detail"))
            raise HTTPException(status_code=502, detail="The generator produced no result")
        if deep == "deep" and session is not None:
            for event in _deep_turn_events(session, turn, gpu_session.current_request_lease()):
                if event.get("type") == "result":
                    return event["data"]
                if event.get("type") == "error":
                    raise HTTPException(status_code=int(event.get("status") or 502), detail=event.get("detail"))
            raise HTTPException(status_code=502, detail="Deep thinking produced no result")
        intent = results_intent(turn.question)
        if intent:
            data = _results_turn(session, turn, intent, search_files)
            if session is not None:
                _apply_turn_to_session(session, turn.question.strip(), data)
            return _enrich_result(data, session)
        req = _ask_request_from_turn(AskRequest, session, turn)
        with interactive_hold():
            result = run_ask(req)
        data = result.model_dump() if hasattr(result, "model_dump") else dict(result)
        if session is not None:
            _remember_search(session, turn)
            _apply_turn_to_session(session, turn.question.strip(), data)
        return _enrich_result(data, session)

    def _stream_turn(session: dict[str, Any] | None, turn: ChatTurnRequest, lease: str = "") -> Iterator[bytes]:
        session = _maybe_resume_prior_session(
            session, turn.question.strip(), resume_prior=bool(turn.resume_prior)
        )
        if session is not None:
            turn.session_id = str(session.get("id") or turn.session_id or "")
        with interactive_hold() if session is not None and office_chat.looks_like_office(turn.question, session) else nullcontext():
            office = _office_route(session, turn)
        deep = _deep_turn_plan(session, turn, preparing=False)
        _drop_skipped_office(session)
        if deep == "confirm" and session is not None:
            payload = _deep_confirm_payload(session, turn.question.strip())
            yield _ndjson(payload["tool_call"])
            yield _ndjson({"type": "result", "data": _enrich_result(payload, session)})
            return
        if deep in {"on", "off"} and session is not None:
            yield _ndjson({"type": "result", "data": _deep_switch_payload(session, turn.question.strip(), deep)})
            return
        if office is not None and session is not None:
            route = session.get("office_route") or office
            for event in _office_turn_events(session, turn, route, deep == "deep", lease):
                yield _ndjson(event)
            return
        kind = "" if office is not None else _generator_kind(session, turn)
        if kind and session is not None:
            for event in _generator_events(session, turn, kind):
                yield _ndjson(event)
            return
        if deep == "deep" and session is not None:
            for event in _deep_turn_events(session, turn, lease):
                yield _ndjson(event)
            return
        intent = results_intent(turn.question)
        if intent:
            yield (
                json.dumps(
                    {
                        "type": "status",
                        "step": "search",
                        "label": "Gathering every search hit…"
                        if intent == "show_all"
                        else "Gathering the search results…",
                    }
                )
                + "\n"
            ).encode("utf-8")
            data = _results_turn(session, turn, intent, search_files)
            if session is not None:
                _apply_turn_to_session(session, turn.question.strip(), data)
            yield (
                json.dumps({"type": "result", "data": _enrich_result(data, session)}) + "\n"
            ).encode("utf-8")
            return
        req = _ask_request_from_turn(AskRequest, session, turn)
        with interactive_hold():
            for event in ask_events(req):
                if event.get("type") == "result" and isinstance(event.get("data"), dict):
                    data = dict(event["data"])
                    if session is not None:
                        if str(data.get("local_intent") or "") == "clarify":
                            _apply_clarify(
                                session,
                                turn.question.strip(),
                                str(data.get("answer") or "").strip()
                                or "What specifically should I look up?",
                            )
                        else:
                            _remember_search(session, turn)
                            _apply_turn_to_session(session, turn.question.strip(), data)
                    event = {"type": "result", "data": _enrich_result(data, session)}
                yield (json.dumps(event) + "\n").encode("utf-8")

    @app.post("/chat/sessions/{session_id}/prepare")
    def chat_session_prepare(session_id: str, turn: ChatTurnRequest) -> dict[str, Any]:
        principal = _require_user()
        session = _get_session(session_id, int(principal.uid))
        turn.session_id = session_id
        return _prepare_turn(session, turn)

    @app.post("/chat/sessions/{session_id}/ask")
    def chat_session_ask(session_id: str, turn: ChatTurnRequest) -> dict[str, Any]:
        principal = _require_user()
        session = _get_session(session_id, int(principal.uid))
        turn.session_id = session_id
        return _run_turn(session, turn)

    @app.post("/chat/sessions/{session_id}/ask/stream")
    def chat_session_ask_stream(session_id: str, turn: ChatTurnRequest) -> StreamingResponse:
        principal = _require_user()
        session = _get_session(session_id, int(principal.uid))
        turn.session_id = session_id
        return _stream_response(_stream_turn(session, turn, gpu_session.current_request_lease()))

    @app.post("/chat/prepare")
    def chat_prepare(turn: ChatTurnRequest) -> dict[str, Any]:
        principal = _require_user()
        session = _session_for(turn, int(principal.uid), create=bool(turn.session_id))
        return _prepare_turn(session, turn)

    @app.post("/chat/ask")
    def chat_ask(turn: ChatTurnRequest) -> dict[str, Any]:
        principal = _require_user()
        session = _session_for(turn, int(principal.uid), create=bool(turn.session_id))
        if turn.session_id and session is None:
            raise HTTPException(status_code=404, detail="Chat session not found")
        return _run_turn(session, turn)

    @app.post("/chat/ask/stream")
    def chat_ask_stream(turn: ChatTurnRequest) -> StreamingResponse:
        principal = _require_user()
        session = _session_for(turn, int(principal.uid), create=bool(turn.session_id))
        return _stream_response(_stream_turn(session, turn, gpu_session.current_request_lease()))

    @app.post("/chat/search")
    def chat_search(req: ChatSearchRequest) -> dict[str, Any]:
        principal = _require_user()
        restrict_path = req.restrict_path
        if req.session_id:
            session = _get_session(req.session_id, int(principal.uid))
            if restrict_path is None:
                restrict_path = session.get("restrict_path")
        show_all = bool(req.show_all)
        rank = False if show_all else bool(req.rank)
        limit = _ALL_RESULTS_LIMIT if show_all and req.limit <= 200 else int(req.limit)
        narrow = False if show_all or not req.narrow else True
        result = search_files(
            q=req.query,
            mode=req.mode,
            limit=limit,
            rank=rank,
            build_context=req.build_context,
            scope=req.scope,
            restrict_path=restrict_path,
        )
        payload = result.model_dump() if hasattr(result, "model_dump") else dict(result)
        match_count = int(payload.get("match_count") or payload.get("candidate_count") or 0)
        from search_narrow import ENORMOUS_HIT_THRESHOLD, narrow_search_question

        if req.session_id:
            session = _get_session(req.session_id, int(principal.uid))
            office_chat.remember_hits(session, list(payload.get("results") or []))
            _remember_search(
                session,
                query=req.query,
                mode=req.mode,
                scope=req.scope,
                restrict_path=restrict_path,
                rank=rank,
                limit=limit,
            )
        if narrow and match_count >= ENORMOUS_HIT_THRESHOLD:
            narrow = narrow_search_question(
                req.query,
                list(payload.get("results") or []),
                match_count,
            )
            payload["needs_narrowing"] = True
            payload["narrow_question"] = narrow
            payload["results"] = []
            payload["selected_paths"] = []
            payload["context"] = None
            if req.session_id:
                session = _get_session(req.session_id, int(principal.uid))
                _apply_clarify(session, req.query.strip(), narrow)
                payload["session"] = _public_session(session)
                payload["session_id"] = session["id"]
        return payload

    @app.get("/chat/tools")
    def chat_tools(session_id: str | None = None) -> dict[str, Any]:
        principal = _require_user()
        uid = int(principal.uid)
        session = _get_session(session_id, uid) if session_id else None
        models = dt.fleet_models(uid)
        try:
            chats, default_chat = chat_models.chat_models()
        except Exception:
            chats, default_chat = [], ""
        chosen = str((session or {}).get("chat_model") or "")
        return {
            "tools": _session_tools(session),
            "chat_models": chats,
            "chat_model": chosen or default_chat,
            "default_chat_model": default_chat,
            "deep_thinking": bool(session and session.get("deep_thinking")),
            "available": bool(models),
            "deep_setup": _deep_setup_state(),
            "models": [
                {"name": row.get("name"), "id": row.get("id"), "label": row.get("label"), "size": row.get("size")}
                for row in models
            ],
            "model": str((session or {}).get("deep_thinking_model") or "") or dt.default_model(models),
        }

    @app.get("/chat/deep-thinking/catalog")
    def chat_deep_catalog(refresh: bool = False) -> dict[str, Any]:
        principal = _require_user()
        try:
            return deep_models.catalog(refresh=refresh, uid=int(principal.uid))
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Could not query Magnitude models: {exc}") from exc

    @app.post("/ops/deep-thinking/engine")
    def ops_deep_engine() -> dict[str, Any]:
        if not deep_models.supported():
            raise HTTPException(status_code=409, detail="DeepThink models need a GPU on this computer")
        try:
            deep_models.install_engine()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Could not install Magnitude: {exc}") from exc
        return {"engine_installed": True}

    @app.get("/chat/deep-thinking/install")
    def chat_deep_install_status() -> dict[str, Any]:
        _require_user()
        return deep_models.status()

    @app.post("/ops/deep-thinking/models")
    def ops_deep_models(req: DeepModelsRequest) -> dict[str, Any]:
        uid = int(_require_user().uid)
        try:
            return deep_models.install(req.models, uid)
        except LookupError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Could not install DeepThink models: {exc}") from exc

    @app.post("/chat/sessions/{session_id}/tools")
    def chat_session_tools(session_id: str, req: ChatToolsRequest) -> dict[str, Any]:
        principal = _require_user()
        uid = int(principal.uid)
        session = _get_session(session_id, uid)
        if req.deep_thinking:
            if not req.model and session.get("deep_thinking_model"):
                known = {str(r.get(k)) for r in dt.fleet_models(uid) for k in ("id", "name")}
                if session["deep_thinking_model"] not in known:
                    session["deep_thinking_model"] = ""
            try:
                dt.fleet_preflight(req.model or str(session.get("deep_thinking_model") or ""), uid)
            except dt.DeepThinkingError as exc:
                raise _deep_http_error(exc) from exc
        changed = bool(session.get("deep_thinking")) != req.deep_thinking
        session.pop("deep_thinking_pending", None)
        session.pop("deep_thinking_decision", None)
        _set_deep_thinking(session, req.deep_thinking, req.model)
        payload: dict[str, Any] = {
            "session_id": session["id"],
            "deep_thinking": bool(session.get("deep_thinking")),
            "model": str(session.get("deep_thinking_model") or ""),
        }
        if changed:
            payload["notifications"] = [{"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}]
        return payload

    @app.post("/chat/sessions/{session_id}/model")
    def chat_session_model(session_id: str, req: ChatModelRequest) -> dict[str, Any]:
        principal = _require_user()
        session = _get_session(session_id, int(principal.uid))
        chats, default_chat = chat_models.chat_models()
        model = req.model.strip()
        if model and model not in {row["name"] for row in chats}:
            raise HTTPException(status_code=400, detail=f"{model} is not an available Chat model")
        session["chat_model"] = "" if model == default_chat else model
        session["updated_at"] = _now()
        _save_session(session)
        return {"session_id": session["id"], "chat_model": session["chat_model"] or default_chat}

    @app.post("/chat/sessions/{session_id}/deep-thinking")
    def chat_deep_thinking(session_id: str, req: DeepThinkingRequest) -> dict[str, Any]:
        principal = _require_user()
        session = _get_session(session_id, int(principal.uid))
        prompt = _check_deep_request(session, req)
        try:
            return _run_deep_request(session, req, prompt, gpu_session.current_request_lease())
        except dt.DeepThinkingError as exc:
            raise _deep_http_error(exc) from exc

    @app.post("/chat/sessions/{session_id}/deep-thinking/stream")
    def chat_deep_thinking_stream(session_id: str, req: DeepThinkingRequest) -> StreamingResponse:
        principal = _require_user()
        session = _get_session(session_id, int(principal.uid))
        prompt = _check_deep_request(session, req)
        lease = gpu_session.current_request_lease()

        def events() -> Iterator[bytes]:
            for event in dt.stream_handoff(lambda status: _run_deep_request(session, req, prompt, lease, status)):
                yield _ndjson(event)

        return _stream_response(events())

    @app.get("/ops/deep-thinking/receive-status")
    def fleet_deep_thinking_status() -> dict[str, Any]:
        return dt.host_status()

    @app.post("/ops/deep-thinking/receive-run")
    def fleet_deep_thinking_run(req: FleetDeepThinkingRequest) -> StreamingResponse:
        messages = [
            {"role": m.get("role", ""), "content": m.get("content", "")}
            for m in req.messages
            if m.get("role") in {"system", "user", "assistant"}
        ]
        if not messages or messages[-1]["role"] != "user":
            raise HTTPException(status_code=400, detail="messages must end with a user turn")
        if req.reasoning_effort not in dt.EFFORTS:
            raise HTTPException(status_code=400, detail=f"Unknown reasoning effort {req.reasoning_effort}")
        if dt._HANDOFF.locked():
            raise HTTPException(status_code=429, detail="Another deep-thinking request is already using the GPU")
        try:
            dt.preflight(req.model, None)
        except dt.DeepThinkingError as exc:
            raise _deep_http_error(exc) from exc

        def work(status: Callable[[str], None]) -> dict[str, Any]:
            return dt.run_handoff(messages, model=req.model, effort=req.reasoning_effort, status=status)

        return _stream_response(_ndjson(event) for event in dt.stream_handoff(work))

    @app.post("/chat/mcp")
    def chat_mcp(body: dict[str, Any] = Body(...), session_id: str | None = None) -> Response:
        principal = _require_user()
        uid = int(principal.uid)
        req_id = body.get("id")
        method = str(body.get("method") or "")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        if body.get("jsonrpc") != "2.0" or not method:
            return JSONResponse(_mcp_error(req_id, -32600, "Invalid Request"))
        if "id" not in body:
            return Response(status_code=202)

        def ok(result: dict[str, Any]) -> JSONResponse:
            return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})

        if method == "initialize":
            return ok({
                "protocolVersion": dt.PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": dt.SERVER_NAME, "version": "1"},
            })
        if method == "ping":
            return ok({})
        if method == "tools/list":
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            sid = str(session_id or params.get("session_id") or meta.get("session_id") or "")
            session = None
            if sid:
                try:
                    session = _get_session(sid, uid)
                except HTTPException:
                    return JSONResponse(_mcp_error(req_id, -32602, "Chat session not found"))
            return ok({"tools": _session_tools(session)})
        if method == "tools/call":
            if params.get("name") != dt.TOOL_NAME:
                return JSONResponse(_mcp_error(req_id, -32602, f"Unknown tool: {params.get('name')}"))
            args = params.get("arguments")
            allowed = {"prompt", "session_id", "model", "reasoning_effort"}
            if not isinstance(args, dict) or set(args) - allowed:
                return JSONResponse(_mcp_error(req_id, -32602, "Invalid arguments"))
            prompt = args.get("prompt")
            sid = args.get("session_id")
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > dt.MAX_PROMPT:
                return JSONResponse(_mcp_error(req_id, -32602, "prompt is required"))
            if not isinstance(sid, str) or not sid:
                return JSONResponse(_mcp_error(req_id, -32602, "session_id is required"))
            model = args.get("model") or ""
            effort = args.get("reasoning_effort") or dt.DEFAULT_EFFORT
            if not isinstance(model, str) or effort not in dt.EFFORTS:
                return JSONResponse(_mcp_error(req_id, -32602, "Invalid model or reasoning_effort"))
            try:
                session = _get_session(sid, uid)
            except HTTPException:
                return JSONResponse(_mcp_error(req_id, -32602, "Chat session not found"))
            if not session.get("deep_thinking"):
                return JSONResponse(_mcp_error(req_id, -32602, "Deep thinking is off for this conversation"))
            req = DeepThinkingRequest(prompt=prompt, model=model[:300] or None, reasoning_effort=effort)
            try:
                result = _run_deep_request(session, req, prompt.strip(), gpu_session.current_request_lease())
            except dt.DeepThinkingError as exc:
                if exc.status == 400:
                    return JSONResponse(_mcp_error(req_id, -32602, exc.detail))
                return ok({
                    "content": [{"type": "text", "text": exc.detail}],
                    "structuredContent": {
                        "answer": "",
                        "model": exc.model or model or dt.DEFAULT_MODEL,
                        "engine": "magnitude",
                        "restored": exc.restored,
                    },
                    "isError": True,
                })
            structured = {k: result[k] for k in ("answer", "model", "engine", "restored", "timings_ms")}
            return ok({
                "content": [{"type": "text", "text": result["answer"]}],
                "structuredContent": structured,
                "isError": False,
            })
        return JSONResponse(_mcp_error(req_id, -32601, f"Method not found: {method}"))
