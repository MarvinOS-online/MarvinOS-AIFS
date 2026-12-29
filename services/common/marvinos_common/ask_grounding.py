"""Post-check Ask answers against assembled source context."""

from __future__ import annotations

import re
from pathlib import Path

# Double / curly quotes only — ASCII apostrophes are too common in prose
# ("John's", "don't") and caused false grounding refusals.
_ASK_QUOTE_RE = re.compile(r"[\"“”]([^\"“”]{8,240})[\"“”]")

# Near-duplicate line collapse (small models often stutter the same bullet).
_WS_RE = re.compile(r"\s+")


def _norm_line(line: str) -> str:
    return _WS_RE.sub(" ", (line or "").strip().casefold())


_QUOTE_PUNCT_RE = re.compile(r"[^\w\s|]+", re.UNICODE)


def _norm_quote_span(text: str) -> str:
    """Fold quotes so a page title still matches when a comma or dash is dropped."""
    folded = _QUOTE_PUNCT_RE.sub(" ", (text or "").casefold())
    return _WS_RE.sub(" ", folded).strip()


def _quote_in_context(quote: str, context: str) -> bool:
    raw = (quote or "").strip()
    ctx = context or ""
    if raw and raw.casefold() in ctx.casefold():
        return True
    needle = _norm_quote_span(raw)
    haystack = _norm_quote_span(ctx)
    return bool(needle) and needle in haystack


def collapse_repeated_answer(answer: str, *, max_run: int = 1) -> str:
    """Drop consecutive near-duplicate lines/bullets from a model answer.

    Keeps the first occurrence of a stuttered run. Also removes later exact
    repeats of a long line (≥60 chars) that already appeared earlier — the
    usual end-of-answer loop pattern on 3B/7B instruct models.
    """
    text = (answer or "").strip()
    if not text:
        return text
    lines = text.splitlines()
    out: list[str] = []
    prev_norm = ""
    run = 0
    seen_long: set[str] = set()
    for line in lines:
        norm = _norm_line(line)
        if not norm:
            if out and out[-1] != "":
                out.append("")
            continue
        if norm == prev_norm:
            run += 1
            if run > max_run:
                continue
        else:
            run = 1
            prev_norm = norm
        if len(norm) >= 60 and norm in seen_long:
            continue
        if len(norm) >= 60:
            seen_long.add(norm)
        out.append(line.rstrip())
    # Trim trailing blank lines
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out).strip()

# Path-like or filename citations the model may invent.
_BACKTICK_NAME_RE = re.compile(r"`([^`\n]{1,240})`")
_PAREN_FILENAME_RE = re.compile(
    r"\(([^()\n]{1,240}\.[A-Za-z0-9]{1,12})\)"
)
_PATH_TOKEN_RE = re.compile(
    r"(?<![\w./-])((?:/[\w.-]+){2,}|\b[\w.-]+\.[A-Za-z0-9]{1,12}\b)"
)

# Common prose words that look like "name.ext" but are not file citations.
_FILENAME_STOPWORDS = {
    "e.g",
    "i.e",
    "etc.",
    "vs.",
    "mr.",
    "mrs.",
    "ms.",
    "dr.",
    "inc.",
    "ltd.",
    "fig.",
    "eq.",
}


def ask_citations(selected_paths: list[str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for path in selected_paths or []:
        p = (path or "").strip()
        if not p or p in seen:
            continue
        seen.add(p)
        out.append({"path": p, "filename": Path(p).name})
    return out


def _allowed_name_set(selected_paths: list[str] | None, context: str) -> set[str]:
    """Basenames and path fragments the answer is allowed to cite."""
    allowed: set[str] = set()
    for path in selected_paths or []:
        p = (path or "").strip()
        if not p:
            continue
        allowed.add(p.casefold())
        name = Path(p).name.casefold()
        if name:
            allowed.add(name)
        # Parent directory name sometimes appears in citations (skip tiny fragments).
        parent = Path(p).parent.name.casefold()
        if parent and len(parent) >= 3 and parent not in {".", "/", ""}:
            allowed.add(parent)
    ctx = context or ""
    for match in _PATH_TOKEN_RE.finditer(ctx):
        token = (match.group(1) or "").strip()
        if not token:
            continue
        allowed.add(token.casefold())
        name = Path(token.replace("\\", "/")).name.casefold()
        if name and len(name) >= 3:
            allowed.add(name)
    return {x for x in allowed if x and len(x) >= 2}


def _extract_cited_names(answer: str) -> list[str]:
    """Pull path-like / filename tokens the model presented as citations."""
    text = answer or ""
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        token = (raw or "").strip().strip(".,;:!?")
        if not token or token.casefold() in seen:
            return
        # Prefer path-like or extension-bearing names.
        has_slash = "/" in token or "\\" in token
        has_ext = bool(re.search(r"\.[A-Za-z0-9]{1,12}$", token))
        if not has_slash and not has_ext:
            return
        base = Path(token.replace("\\", "/")).name.casefold()
        if base in _FILENAME_STOPWORDS:
            return
        if has_ext and not has_slash:
            ext = Path(token).suffix
            if len(ext) < 2:
                return
        seen.add(token.casefold())
        found.append(token)

    for match in _BACKTICK_NAME_RE.finditer(text):
        _add(match.group(1) or "")
    for match in _PAREN_FILENAME_RE.finditer(text):
        _add(match.group(1) or "")
    for match in _PATH_TOKEN_RE.finditer(text):
        _add(match.group(1) or "")
    return found


def _strip_cite_punct(token: str) -> str:
    return (token or "").strip().strip(".,;:!?\"'“”")


def _name_allowed(token: str, allowed: set[str], context: str) -> bool:
    raw = _strip_cite_punct(token)
    # Models sometimes cite several files in one token: "a.docx / b.odt"
    parts = re.split(r"\s*/\s*|\s*;\s*|\s+and\s+", raw)
    if len(parts) > 1:
        return all(_name_allowed(p, allowed, context) for p in parts if p.strip())

    cf = raw.casefold()
    if cf in allowed:
        return True
    base = Path(raw.replace("\\", "/")).name.casefold()
    if base in allowed:
        return True
    ctx = (context or "").casefold()
    # Exact token/basename must appear as a contiguous substring in context.
    if len(cf) >= 3 and cf in ctx:
        return True
    if len(base) >= 3 and base in ctx:
        return True
    # Wildcard citations like SOW-22-hours*.odt against selected basenames.
    if "*" in base:
        pat = re.compile(
            "^" + re.escape(base).replace(r"\*", ".*") + "$",
            re.IGNORECASE,
        )
        for item in allowed:
            name = Path(item).name
            if pat.match(name) or pat.match(item):
                return True
    # Basename must match an allowed path suffix / equality (not tiny substrings).
    for item in allowed:
        if len(base) >= 3 and (item == base or item.endswith("/" + base) or item.endswith(base)):
            if item.endswith(base) and len(item) >= len(base):
                return True
        if len(cf) >= 3 and (item == cf or item.endswith(cf) or cf.endswith(item) and len(item) >= 5):
            return True
        # Stem prefix: resume-wipro.docx ↔ resume-wipro
        item_stem = Path(item).stem.casefold()
        base_stem = Path(base).stem.casefold() if base else ""
        if base_stem and item_stem and (
            base_stem == item_stem
            or base_stem.startswith(item_stem)
            or item_stem.startswith(base_stem)
        ):
            if len(base_stem) >= 5 and len(item_stem) >= 5:
                return True
    return False


def verify_ask_grounding(
    answer: str,
    context: str,
    *,
    selected_paths: list[str] | None = None,
) -> tuple[str, bool]:
    """Refuse answers that invent quotes or filenames not present in sources.

    Returns ``(answer_or_refusal, grounded)``. Unquoted prose still relies on the
    model prompt; this is a hard post-check for fabricated quotations and
    invented path/filename citations.
    """
    ctx = (context or "").casefold()
    text = (answer or "").strip()
    if not text:
        return text, True
    if not ctx or ctx.strip() in {"(none)", "(no source context found)"}:
        refusal = (
            "I could not find grounded source context for that question, "
            "so I am not inventing an answer from the files."
        )
        return refusal, False

    allowed = _allowed_name_set(selected_paths, context or "")

    bad_quotes: list[str] = []
    for match in _ASK_QUOTE_RE.finditer(text):
        quote = _strip_cite_punct(match.group(1) or "")
        if not quote:
            continue
        # Filename/path citations in quotes are OK when they match selected sources.
        looks_like_file = bool(
            re.search(r"[/\\]|\.[A-Za-z0-9]{1,12}\*?$", quote)
        ) or ("*" in quote)
        if looks_like_file and _name_allowed(quote, allowed, context or ""):
            continue
        if _quote_in_context(quote, context or ""):
            continue
        bad_quotes.append(quote)

    if bad_quotes:
        preview = "; ".join(f'"{q[:80]}"' for q in bad_quotes[:3])
        refusal = (
            "I could not verify one or more quoted claims against the selected "
            f"source files ({preview}). Please rephrase or pick different sources."
        )
        return refusal, False

    bad_names = [
        name
        for name in _extract_cited_names(text)
        if not _name_allowed(name, allowed, context or "")
    ]
    if bad_names:
        preview = "; ".join(f"`{n[:80]}`" for n in bad_names[:3])
        refusal = (
            "I could not verify one or more cited filenames against the selected "
            f"sources ({preview}). Please rephrase or pick different sources."
        )
        return refusal, False

    return text, True
