"""Parse the text model's judgment of whether a spoken Chat turn ended."""

from __future__ import annotations

import json
import re
from typing import Any

CONVERSATION_END_SYSTEM = (
    "You decide whether a person just ended a spoken conversation. "
    "Judge the latest utterance the way a person would, without a fixed closer list. "
    "A greeting, a new question, a clarification, or a continued topic means the "
    "conversation continues. A goodbye, a wrap-up, or a clear sign they are finished "
    'means the conversation ended. Reply with JSON only: {"ended": true} or '
    '{"ended": false}.'
)


def parse_conversation_end(payload: Any) -> bool:
    """Return True only when the model clearly says the conversation ended.

    Unparseable replies keep the conversation open.
    """
    if isinstance(payload, dict) and "ended" in payload and "message" not in payload:
        return _as_ended(payload.get("ended"))

    text = ""
    if isinstance(payload, dict):
        message = payload.get("message")
        if isinstance(message, dict):
            text = str(message.get("content") or "")
        elif payload.get("response"):
            text = str(payload.get("response") or "")
        else:
            text = str(payload.get("content") or "")
    else:
        text = str(payload or "")
    text = text.strip()
    if not text:
        return False

    match = re.search(r"\{[^{}]*\}", text, re.S)
    blob = match.group(0) if match else text
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict) and "ended" in data:
        return _as_ended(data.get("ended"))

    lowered = text.lower()
    if re.search(r"\bended\s*[:=]\s*true\b", lowered):
        return True
    if re.search(r"\bended\s*[:=]\s*false\b", lowered):
        return False
    return False


def _as_ended(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1", "ended"}
    return bool(value)
