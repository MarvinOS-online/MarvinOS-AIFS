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
