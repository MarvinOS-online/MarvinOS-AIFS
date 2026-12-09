"""Small Markdown subset rendered as Pango markup for Gtk.Label."""

from __future__ import annotations

import html
import re


def to_pango(text: str) -> str:
    raw = (text or "").replace("\r\n", "\n")
    blocks: list[tuple[str, str]] = []
    fence = re.compile(r"```[a-zA-Z0-9_-]*\n?([\s\S]*?)```")
    last = 0
    for match in fence.finditer(raw):
        if match.start() > last:
            blocks.append(("text", raw[last : match.start()]))
        blocks.append(("code", match.group(1).rstrip("\n")))
        last = match.end()
    if last < len(raw):
        blocks.append(("text", raw[last:]))

    out: list[str] = []
    for kind, value in blocks:
        if kind == "code":
            out.append(f'<tt>{html.escape(value)}</tt>')
            continue
        out.append(_text_block(value))
    return "\n".join(part for part in out if part).strip() or html.escape(text or "")


def _inline(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(r"`([^`]+)`", r"<tt>\1</tt>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<i>\1</i>", escaped)
    return escaped


def _text_block(value: str) -> str:
    lines = value.split("\n")
    parts: list[str] = []
    paragraph: list[str] = []

    def flush() -> None:
        if paragraph:
            parts.append(_inline(" ".join(paragraph)))
            paragraph.clear()

    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped:
            flush()
            i += 1
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if heading:
            flush()
            parts.append(f"<b>{_inline(heading.group(2))}</b>")
            i += 1
            continue
        if re.match(r"^[-*+]\s+", stripped):
            flush()
            items = []
            while i < len(lines) and re.match(r"^[-*+]\s+", lines[i].strip()):
                items.append("• " + _inline(re.sub(r"^[-*+]\s+", "", lines[i].strip())))
                i += 1
            parts.append("\n".join(items))
            continue
        if re.match(r"^\d+\.\s+", stripped):
            flush()
            items = []
            n = 1
            while i < len(lines) and re.match(r"^\d+\.\s+", lines[i].strip()):
                body = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                items.append(f"{n}. {_inline(body)}")
                n += 1
                i += 1
            parts.append("\n".join(items))
            continue
        paragraph.append(stripped)
        i += 1
    flush()
    return "\n".join(parts)
