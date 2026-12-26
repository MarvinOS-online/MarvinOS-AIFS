"""Ask a follow-up when a Chat search returns too many hits to answer from."""

from __future__ import annotations

from pathlib import Path
from typing import Any

ENORMOUS_HIT_THRESHOLD = 40
NARROW_SEARCH_FALLBACK = (
    "That search turned up a huge pile of information — more than I can comfortably "
    "work through in one go. Could you narrow it down a little? A person, a date, "
    "a folder, or a more specific topic would help a lot."
)


def search_needs_narrowing(result: Any) -> bool:
    if result is None:
        return False
    if isinstance(result, dict):
        count = int(result.get("match_count") or result.get("candidate_count") or 0)
    else:
        count = int(getattr(result, "match_count", 0) or getattr(result, "candidate_count", 0) or 0)
    return count >= ENORMOUS_HIT_THRESHOLD


def hit_narrow_brief(hit: Any) -> str:
    if isinstance(hit, dict):
        name = str(hit.get("filename") or Path(str(hit.get("path") or "")).name)
        summary = str(hit.get("summary") or hit.get("snippet") or "")
    else:
        name = str(getattr(hit, "filename", None) or Path(str(getattr(hit, "path", "") or "")).name)
        summary = str(getattr(hit, "summary", None) or getattr(hit, "snippet", None) or "")
    summary = " ".join(summary.split())[:140]
    return f"{name}: {summary}".strip(": ")


def narrow_search_question(question: str, hits: list[Any], count: int) -> str:
    samples = [hit_narrow_brief(hit) for hit in list(hits or [])[:12] if hit]
    try:
        from marvinos_common.token_engine import scheduled_chat

        reply = scheduled_chat(
            [
                {
                    "role": "system",
                    "content": (
                        "A file or RAG search returned far too many hits to answer well. "
                        "Tell the person, in a friendly spoken voice, that the request "
                        "brought back an enormous amount of information and you need to "
                        "narrow it down. Then ask one or two meaningful follow-up questions "
                        "that would actually shrink the pile, using the sample filenames "
                        "and summaries when they help. Do not answer the original question. "
                        "Do not mention RAG, indexes, or pruning."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Question: {question}\n"
                        f"Hit count: {count}\n"
                        "Sample hits:\n" + "\n".join(samples)
                    ),
                },
            ],
            role="text",
            priority="interactive",
            options={"temperature": 0.3, "num_predict": 180},
            timeout=45.0,
        )
        message = reply.get("message") if isinstance(reply, dict) else None
        text = ""
        if isinstance(message, dict):
            text = str(message.get("content") or "").strip()
        if not text and isinstance(reply, dict):
            text = str(reply.get("response") or "").strip()
        if text:
            return text
    except Exception:
        pass
    return NARROW_SEARCH_FALLBACK
