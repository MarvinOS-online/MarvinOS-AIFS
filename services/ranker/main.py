from __future__ import annotations

import json
import re
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from marvinos_common import gpu_session

from marvinos_common.config import get_settings
from marvinos_common.ollama_client import OllamaClient
from marvinos_common.prompts import PromptLoader
from marvinos_common.util import setup_logging

settings = get_settings()
settings.ensure_dirs()
log = setup_logging(settings.logs_dir, "ranker")
ollama = OllamaClient(settings.ollama_base_url, timeout=180.0, role="text", priority="interactive")
prompts = PromptLoader(settings.prompts_dir)

app = FastAPI(title="MarvinOS Ranker", version="0.2.0")

# Pairwise bubble sort is O(n²) LLM calls — keep the working set bounded.
_PAIRWISE_MAX = 28
_DOC_CARD_CHARS = 420


class Candidate(BaseModel):
    id: int | None = None
    path: str
    filename: str | None = ""
    mime_type: str | None = ""
    summary: str | None = None
    fact_card: str | None = None
    tags: list[str] | None = None
    modified_time: str | None = None
    fts_score: float | None = None
    rag_score: float | None = None
    sources: list[str] = Field(default_factory=list)
    snippet: str | None = None

    model_config = {"extra": "ignore"}


class RankRequest(BaseModel):
    user_query: str
    candidates: list[Candidate]
    limit: int = 10
    # pairwise_bubble: small model A/B compares + bubble sort (Ask default).
    # batch: one-shot JSON ranking (legacy).
    strategy: str = "pairwise_bubble"


class RankedItem(BaseModel):
    id: int | None = None
    path: str
    relevance_score: float
    selected: bool
    rationale: str = ""
    sources: list[str] = Field(default_factory=list)
    filename: str = ""
    summary: str | None = None


class RankResponse(BaseModel):
    ranked: list[RankedItem]
    selected_document_ids: list[int] = Field(default_factory=list)
    selected_paths: list[str] = Field(default_factory=list)
    strategy: str = "pairwise_bubble"
    comparisons: int = 0


def _parse_rank_json(text: str) -> list[dict[str, Any]]:
    text = text.strip()
    match = re.search(r"\{[\s\S]*\}|\[[\s\S]*\]", text)
    if not match:
        return []
    raw = match.group(0)
    data = json.loads(raw)
    if isinstance(data, dict):
        items = data.get("results") or data.get("ranked") or data.get("documents") or []
        return list(items)
    if isinstance(data, list):
        return list(data)
    return []


def _filename_query_boost(query: str, filename: str) -> float:
    tokens = [t for t in re.findall(r"[a-z0-9]+", (query or "").lower()) if len(t) >= 3]
    if not tokens:
        return 0.0
    name = (filename or "").lower()
    hits = sum(1 for t in tokens if t in name)
    return hits / len(tokens)


def _heuristic_score(query: str, c: Candidate) -> float:
    fts = abs(c.fts_score or 0)
    fts_signal = 1.0 / (1.0 + fts) if c.fts_score is not None else 0.0
    rag_signal = float(c.rag_score or 0.0)
    score = max(fts_signal, rag_signal)
    if c.fts_score is not None and c.rag_score is not None:
        score = 0.45 * fts_signal + 0.55 * rag_signal
    score += 0.35 * _filename_query_boost(query, c.filename or "")
    return score


def _doc_card(c: Candidate) -> str:
    """Compact card for pairwise prompts."""
    bits = [
        f"filename: {c.filename or ''}",
        f"path: {c.path}",
    ]
    summary = (c.summary or "").strip()
    if summary:
        bits.append(f"summary: {summary[:280]}")
    snippet = (c.snippet or "").strip()
    if snippet and snippet[:120] not in summary:
        bits.append(f"snippet: {snippet[:200]}")
    fact = (c.fact_card or "").strip()
    if fact:
        # Prefer early identity / attributed lines.
        bits.append(f"facts: {fact[:220]}")
    if c.sources:
        bits.append(f"sources: {','.join(c.sources)}")
    return "\n".join(bits)[:_DOC_CARD_CHARS]


def _parse_ab_choice(raw: str) -> str | None:
    text = (raw or "").strip().upper()
    if not text:
        return None
    # Prefer a lone A/B on the first line.
    first = text.splitlines()[0].strip()
    m = re.match(r"^([AB])\b", first)
    if m:
        return m.group(1)
    m = re.search(r"\b([AB])\b", text)
    return m.group(1) if m else None


def pairwise_b_more_relevant(
    query: str,
    doc_a: Candidate,
    doc_b: Candidate,
    *,
    generate: Callable[..., str] | None = None,
) -> bool:
    """True when Document B is more relevant than Document A for ``query``."""
    gen = generate or (
        lambda prompt: ollama.generate(
            settings.ranking_model,
            prompt,
            options={
                "temperature": 0.0,
                "num_predict": 8,
                "repeat_penalty": 1.1,
            },
            role="text",
            priority="interactive",
        )
    )
    try:
        prompt, _version = prompts.render(
            "pairwise_rank.txt",
            user_query=query,
            doc_a=_doc_card(doc_a),
            doc_b=_doc_card(doc_b),
        )
    except FileNotFoundError:
        prompt = (
            "Reply with only A or B.\n"
            f"Question:\n{query}\n\n"
            f"Document A:\n{_doc_card(doc_a)}\n\n"
            f"Document B:\n{_doc_card(doc_b)}\n"
        )
    try:
        raw = gen(prompt)
    except Exception as exc:
        log.info(f"pairwise compare failed; heuristic err={exc}")
        return _heuristic_score(query, doc_b) > _heuristic_score(query, doc_a)
    choice = _parse_ab_choice(raw)
    if choice == "B":
        return True
    if choice == "A":
        return False
    # Ambiguous model output — fall back to heuristic.
    return _heuristic_score(query, doc_b) > _heuristic_score(query, doc_a)


def bubble_sort_candidates(
    query: str,
    candidates: list[Candidate],
    *,
    compare: Callable[[str, Candidate, Candidate], bool] | None = None,
) -> tuple[list[Candidate], int]:
    """Bubble sort so more-relevant documents float toward index 0.

    ``compare(query, a, b)`` returns True when B is more relevant than A
    (adjacent pair should swap).
    """
    items = list(candidates)
    n = len(items)
    comparisons = 0
    is_b_better = compare or (
        lambda q, a, b: pairwise_b_more_relevant(q, a, b)
    )
    for i in range(n):
        swapped = False
        for j in range(0, n - i - 1):
            comparisons += 1
            if is_b_better(query, items[j], items[j + 1]):
                items[j], items[j + 1] = items[j + 1], items[j]
                swapped = True
        if not swapped:
            break
    return items, comparisons


def _heuristic_rank(query: str, candidates: list[Candidate]) -> list[tuple[float, Candidate]]:
    scored = [(_heuristic_score(query, c), c) for c in candidates]
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "ollama": ollama.healthy()}


@app.post("/rank", response_model=RankResponse)
def rank(req: RankRequest, request: Request) -> RankResponse:
    lease_token = gpu_session.bind_request_lease(
        request.headers.get(gpu_session.LEASE_HEADER)
    )
    try:
        return _rank(req)
    finally:
        gpu_session.reset_request_lease(lease_token)


def _rank(req: RankRequest) -> RankResponse:
    if gpu_session.blocks_current_request():
        raise HTTPException(
            status_code=429,
            detail="GPU reserved for an active voice session",
            headers={"Retry-After": "5"},
        )
    if not req.candidates:
        return RankResponse(ranked=[], strategy=req.strategy or "pairwise_bubble")

    strategy = (req.strategy or "pairwise_bubble").strip().lower()
    comparisons = 0

    if strategy in {"pairwise", "pairwise_bubble", "bubble"}:
        # Expansive pool in → heuristic head → pairwise bubble sort.
        pre = _heuristic_rank(req.user_query, req.candidates)
        head = [c for _score, c in pre[:_PAIRWISE_MAX]]
        ordered, comparisons = bubble_sort_candidates(req.user_query, head)
        ranked: list[RankedItem] = []
        n = len(ordered)
        for i, c in enumerate(ordered):
            # Monotone scores from the final bubble order (1.0 … ~0.2).
            score = 1.0 - (i / max(n, 1)) * 0.8
            ranked.append(
                RankedItem(
                    id=c.id,
                    path=c.path,
                    filename=c.filename or "",
                    summary=c.summary,
                    relevance_score=score,
                    selected=i < max(req.limit, 8),
                    rationale=f"pairwise bubble position {i + 1}/{n}",
                    sources=c.sources,
                )
            )
        # Append any candidates beyond the pairwise window in heuristic order.
        seen = {c.path for c in ordered}
        for score, c in pre:
            if c.path in seen:
                continue
            ranked.append(
                RankedItem(
                    id=c.id,
                    path=c.path,
                    filename=c.filename or "",
                    summary=c.summary,
                    relevance_score=min(0.15, score),
                    selected=False,
                    rationale="outside pairwise window",
                    sources=c.sources,
                )
            )
        ranked = ranked[: max(req.limit, len(ordered))]
        selected = [r for r in ranked if r.selected][: max(req.limit, 8)]
        if not selected and ranked:
            ranked[0].selected = True
            selected = [ranked[0]]
        log.info(
            "pairwise bubble sorted n=%s comparisons=%s query=%r",
            len(ordered),
            comparisons,
            (req.user_query or "")[:80],
        )
        return RankResponse(
            ranked=ranked,
            selected_document_ids=[r.id for r in selected if r.id is not None],
            selected_paths=[r.path for r in selected],
            strategy="pairwise_bubble",
            comparisons=comparisons,
        )

    # ---- legacy batch JSON ranking ----
    compact = []
    for i, c in enumerate(req.candidates[:40]):
        compact.append(
            {
                "index": i,
                "id": c.id,
                "path": c.path,
                "filename": c.filename,
                "mime_type": c.mime_type,
                "summary": (c.summary or "")[:500],
                "fts_score": c.fts_score,
                "rag_score": c.rag_score,
                "sources": c.sources,
                "snippet": (c.snippet or "")[:300],
            }
        )
    prompt, _version = prompts.render(
        "ranking.txt",
        user_query=req.user_query,
        candidate_documents=json.dumps(compact, indent=2),
    )
    try:
        raw = ollama.generate(
            settings.ranking_model,
            prompt,
            options={"temperature": 0.0, "num_predict": 1024},
        )
        parsed = _parse_rank_json(raw)
    except Exception as exc:
        log.info(f"ranker model failed; falling back to heuristic err={exc}")
        parsed = []

    by_index = {i: c for i, c in enumerate(req.candidates[:40])}
    ranked = []
    if parsed:
        for item in parsed:
            idx = item.get("index")
            if idx is None:
                path = item.get("path")
                cand = next((c for c in req.candidates if c.path == path), None)
            else:
                cand = by_index.get(int(idx))
            if not cand:
                continue
            score = float(item.get("relevance_score", item.get("score", 0)))
            selected = bool(item.get("selected", score >= 0.5))
            ranked.append(
                RankedItem(
                    id=cand.id,
                    path=cand.path,
                    filename=cand.filename or "",
                    summary=cand.summary,
                    relevance_score=score,
                    selected=selected,
                    rationale=str(item.get("rationale", "")),
                    sources=cand.sources,
                )
            )
    else:
        for score, c in _heuristic_rank(req.user_query, req.candidates):
            ranked.append(
                RankedItem(
                    id=c.id,
                    path=c.path,
                    filename=c.filename or "",
                    summary=c.summary,
                    relevance_score=score,
                    selected=score >= 0.25,
                    rationale="heuristic fallback",
                    sources=c.sources,
                )
            )

    ranked.sort(key=lambda r: r.relevance_score, reverse=True)
    ranked = ranked[: req.limit]
    selected = [r for r in ranked if r.selected]
    if not selected and ranked:
        ranked[0].selected = True
        selected = [ranked[0]]
    return RankResponse(
        ranked=ranked,
        selected_document_ids=[r.id for r in selected if r.id is not None],
        selected_paths=[r.path for r in selected],
        strategy="batch",
        comparisons=0,
    )
