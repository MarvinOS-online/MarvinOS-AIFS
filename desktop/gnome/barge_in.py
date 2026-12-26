"""Judge speech heard while Chat is talking, and parse short yes/no replies."""

from __future__ import annotations

import json
import re
from typing import Any

BARGE_RELEVANCE_SYSTEM = (
    "You decide whether speech heard while the assistant was talking is meant "
    "for the assistant and belongs in the current conversation. "
    "A follow-up, correction, interruption, or new request for the assistant is relevant. "
    "Talking to someone else, background remarks, and speech that does not fit the "
    'conversation are not relevant. Reply with JSON only: {"relevant": true} or '
    '{"relevant": false}.'
)

_YES = {
    "yes",
    "yeah",
    "yep",
    "yup",
    "sure",
    "please",
    "continue",
    "goahead",
    "keepgoing",
    "iwastalkingtoyou",
    "talkingtoyou",
    "yesplease",
}
_NO = {
    "no",
    "nope",
    "nah",
    "stop",
    "dont",
    "donot",
    "notyou",
    "wasnttalkingtoyou",
    "nottalkingtoyou",
    "someoneelse",
}


def parse_barge_relevance(payload: Any) -> bool | None:
    """Return True/False when the model is clear, else None."""
    if isinstance(payload, dict) and "relevant" in payload and "message" not in payload:
        return _as_bool(payload.get("relevant"))

    text = _payload_text(payload)
    if not text:
        return None
    match = re.search(r"\{[^{}]*\}", text, re.S)
    blob = match.group(0) if match else text
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict) and "relevant" in data:
        return _as_bool(data.get("relevant"))

    lowered = text.lower()
    if re.search(r"\brelevant\s*[:=]\s*true\b", lowered):
        return True
    if re.search(r"\brelevant\s*[:=]\s*false\b", lowered):
        return False
    return None


def parse_yes_no(text: str) -> str:
    """Return 'yes', 'no', or '' when the spoken reply is unclear."""
    raw = re.sub(r"[^a-z0-9]+", "", (text or "").strip().lower())
    if not raw:
        return ""
    if raw in _YES or raw.startswith("yes") or raw.startswith("yeah"):
        return "yes"
    if raw in _NO or raw.startswith("no") or raw.startswith("nope"):
        return "no"
    spoken = (text or "").strip().lower()
    if re.search(r"\b(no|nope|nah|stop|don't|do not|wasn't|was not)\b", spoken):
        return "no"
    if re.search(r"\b(yes|yeah|yep|sure|continue|please do)\b", spoken):
        return "yes"
    return ""


def _payload_text(payload: Any) -> str:
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, dict):
            return str(message.get("content") or "").strip()
        if payload.get("response"):
            return str(payload.get("response") or "").strip()
        return str(payload.get("content") or "").strip()
    return str(payload or "").strip()


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "yes", "1", "relevant"}:
            return True
        if lowered in {"false", "no", "0"}:
            return False
    return None
