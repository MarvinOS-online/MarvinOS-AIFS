"""Judge speech heard while Chat is talking, and parse short yes/no replies."""

from __future__ import annotations

import json
import re
from typing import Any

BARGE_RELEVANCE_SYSTEM = (
    "You decide how likely it is that speech heard while the assistant was talking "
    "is meant for the assistant because it is related to the previous topic. "
    "A follow-up, correction, opinion, or new request about that topic is likely "
    "addressed to the assistant. Talking to someone else, background remarks, and "
    "speech that does not fit the conversation are unlikely. Reply with JSON only: "
    '{"likelihood": 0.0} where likelihood is a number from 0 to 1.'
)
_NOT_ADDRESSED_RE = re.compile(
    r"(?:"
    r"\b(?:i\s+)?(?:wasn'?t|was\s+not|am\s+not|i'?m\s+not|not)\s+"
    r"(?:speaking|talking)\s+to\s+you\b"
    r"|\bnot\s+you\b"
    r"|\btalking\s+to\s+someone\s+else\b"
    r"|\bspeaking\s+to\s+someone\s+else\b"
    r"|\bi\s+wasn'?t\s+talking\s+to\s+you\b"
    r")",
    re.IGNORECASE,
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


def parse_barge_likelihood(payload: Any) -> float | None:
    """Return a 0..1 likelihood that the heard speech is addressed to Chat."""
    data = _payload_object(payload)
    if isinstance(data, dict):
        for key in ("likelihood", "probability", "score", "confidence"):
            if key in data:
                value = _as_likelihood(data.get(key))
                if value is not None:
                    return value
        if "relevant" in data:
            flag = _as_bool(data.get("relevant"))
            if flag is True:
                return 1.0
            if flag is False:
                return 0.0
    text = _payload_text(payload)
    if not text:
        return None
    match = re.search(
        r"\b(?:likelihood|probability|score|confidence)\s*[:=]\s*([0-9]*\.?[0-9]+)\b",
        text,
        re.IGNORECASE,
    )
    if match:
        return _as_likelihood(match.group(1))
    judged = parse_barge_relevance(payload)
    if judged is True:
        return 1.0
    if judged is False:
        return 0.0
    return None


def looks_not_addressed(text: str) -> bool:
    """True when the speaker says they were not talking to Chat."""
    return bool(_NOT_ADDRESSED_RE.search(text or ""))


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


def _payload_object(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict) and "message" not in payload and (
        "likelihood" in payload or "relevant" in payload or "probability" in payload
    ):
        return payload
    text = _payload_text(payload)
    if not text:
        return None
    match = re.search(r"\{[^{}]*\}", text, re.S)
    blob = match.group(0) if match else text
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _as_likelihood(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 1.0:
        number = number / 100.0
    if number < 0.0 or number > 1.0:
        return None
    return number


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
