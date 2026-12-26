"""Host-local Chat API: sessions, grounded turns, search, and Chat launch.

The GTK Chat window does not need to be running. File API owns conversation
state for the calling desktop user. Launching the Chat window is optional.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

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

_LOCK = threading.Lock()
_SESSIONS: dict[str, dict[str, Any]] = {}
_LOADED_UIDS: set[int] = set()
_RESUME_CHECKED: set[str] = set()


class ChatSessionCreate(BaseModel):
    restrict_path: str | None = None
    assistant_name: str | None = None
    mode: Literal["filesystem", "rag", "both", "web", "rag-web", "auto", "host-diagnosis"] = "auto"
    scope: Literal["local", "fleet"] = "local"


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


class ChatSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=_MAX_QUESTION)
    mode: Literal["filesystem", "rag", "both"] = "both"
    scope: Literal["local", "fleet"] = "local"
    limit: int = Field(25, ge=1, le=200)
    rank: bool = True
    build_context: bool = True
    restrict_path: str | None = None
    session_id: str | None = None


class ChatUtteranceRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=_MAX_QUESTION)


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


def chat_sources(data: dict[str, Any]) -> list[dict[str, Any]]:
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
    if session.get("history"):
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
    history.append(assistant_turn)
    session["history"] = history
    intent = str(data.get("local_intent") or "")
    if intent in {"health", "chat", "clarify"}:
        session["reuse_paths"] = []
        session["reuse_context"] = ""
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
) -> Any:
    search_again = bool(turn.search_again)
    history = list((session or {}).get("history") or [])
    reuse_paths = [] if search_again else list((session or {}).get("reuse_paths") or [])
    reuse_context = "" if search_again else str((session or {}).get("reuse_context") or "")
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
    return AskRequest(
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

    def _run_turn(session: dict[str, Any] | None, turn: ChatTurnRequest) -> dict[str, Any]:
        session = _maybe_resume_prior_session(
            session, turn.question.strip(), resume_prior=bool(turn.resume_prior)
        )
        if session is not None:
            turn.session_id = str(session.get("id") or turn.session_id or "")
        req = _ask_request_from_turn(AskRequest, session, turn)
        with interactive_hold():
            result = run_ask(req)
        data = result.model_dump() if hasattr(result, "model_dump") else dict(result)
        if session is not None:
            _apply_turn_to_session(session, turn.question.strip(), data)
        return _enrich_result(data, session)

    def _stream_turn(session: dict[str, Any] | None, turn: ChatTurnRequest) -> Iterator[bytes]:
        session = _maybe_resume_prior_session(
            session, turn.question.strip(), resume_prior=bool(turn.resume_prior)
        )
        if session is not None:
            turn.session_id = str(session.get("id") or turn.session_id or "")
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
        return StreamingResponse(
            _stream_turn(session, turn),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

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
        return StreamingResponse(
            _stream_turn(session, turn),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/chat/search")
    def chat_search(req: ChatSearchRequest) -> dict[str, Any]:
        principal = _require_user()
        restrict_path = req.restrict_path
        if req.session_id:
            session = _get_session(req.session_id, int(principal.uid))
            if restrict_path is None:
                restrict_path = session.get("restrict_path")
        result = search_files(
            q=req.query,
            mode=req.mode,
            limit=req.limit,
            rank=req.rank,
            build_context=req.build_context,
            scope=req.scope,
            restrict_path=restrict_path,
        )
        payload = result.model_dump() if hasattr(result, "model_dump") else dict(result)
        match_count = int(payload.get("match_count") or payload.get("candidate_count") or 0)
        from search_narrow import ENORMOUS_HIT_THRESHOLD, narrow_search_question

        if match_count >= ENORMOUS_HIT_THRESHOLD:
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
