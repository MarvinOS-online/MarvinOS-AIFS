"""Detect real vision captions versus cheap media metadata stubs."""

from __future__ import annotations

import re

_MEDIA_STUB_RE = re.compile(
    r"^(?:JPEG|JPG|PNG|GIF|WEBP|TIFF|BMP|HEIC|MPO)\s+\d+x\d+(?:\s+\S+)?$",
    re.IGNORECASE,
)


def is_real_vision_description(text: str | None) -> bool:
    """True when text is a vision caption, not a cheap format/size stub."""
    value = (text or "").strip()
    if len(value) < 24:
        return False
    if _MEDIA_STUB_RE.match(value):
        return False
    return True


_COT_START_RE = re.compile(
    r"(?is)^(?:got it|okay|ok|sure|alright|let'?s(?:\s+\w+)?|first[, ]|"
    r"the user\b|i need to|need to\b|wait[, ]|hmm|so focus|also[, ]|"
    r"check the|so the two people are)\b"
)
_COT_MARKERS_RE = re.compile(
    r"(?is)\b(?:let'?s(?:\s+\w+)?|need to\b|check the rules|check the filename|"
    r"don'?t invent|the user\b|focus on the|as per the filename|"
    r"mention readable|structure it|include that|filename mentions|"
    r"searchable tags|return only json|wait[, ]|hmm)\b"
)
_META_SENT_RE = re.compile(
    r"(?is)\b(?:filename|need to|let'?s|mention readable|"
    r"check the rules|check the filename|as per the filename|"
    r"include that|focus on the|the user|rules?:)\b"
)


def _clean_caption(text: str) -> str:
    value = (text or "").strip()
    value = re.sub(r"^```(?:\w+)?\s*", "", value)
    value = re.sub(r"\s*```$", "", value)
    return " ".join(value.split())


def finalize_vision_description(text: str, *, max_chars: int = 600) -> str:
    """Keep a factual caption, including document scans. Drop chain-of-thought."""
    cleaned = _clean_caption(text)
    if not cleaned:
        return ""
    chunks = re.split(
        r"(?<=[.!?])\s+|(?=\b(?:Left|Right|Background)\s+person\b)|(?=\bBackground\b)",
        cleaned,
    )
    factual: list[str] = []
    for sentence in chunks:
        sentence = sentence.strip(" -•\t")
        if len(sentence) < 12:
            continue
        if (
            _COT_START_RE.search(sentence)
            or _COT_MARKERS_RE.search(sentence)
            or _META_SENT_RE.search(sentence)
        ):
            continue
        if not re.search(r"[.!?]$", sentence):
            sentence = sentence.rstrip(":;,") + "."
        if sentence not in factual:
            factual.append(sentence)
    if not factual:
        if (
            is_real_vision_description(cleaned)
            and not _COT_START_RE.search(cleaned)
            and not _META_SENT_RE.search(cleaned)
        ):
            return cleaned[:max_chars].strip()
        return ""
    return " ".join(factual)[:max_chars].strip()
