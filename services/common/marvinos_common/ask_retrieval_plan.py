"""Pre-RAG Ask retrieval planner — LLM names needed *information*.

FTS keywords stay short/entity-focused (AND-friendly). Information need goes into
semantic_query. Clarification only when the model truly cannot tell what to seek.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable


_FALLBACK_STOP = frozenset(
    {
        "tell",
        "me",
        "about",
        "what",
        "whats",
        "which",
        "when",
        "where",
        "why",
        "how",
        "does",
        "did",
        "do",
        "is",
        "are",
        "was",
        "were",
        "can",
        "could",
        "would",
        "should",
        "please",
        "his",
        "her",
        "their",
        "the",
        "a",
        "an",
        "of",
        "for",
        "to",
        "in",
        "on",
        "and",
        "or",
        "with",
        "from",
        "into",
        "some",
        "any",
        "more",
        "know",
        "say",
        "give",
        "show",
        "find",
        "list",
        "describe",
        "explain",
        "summarize",
        "summary",
        "professional",
        "profession",
        "expertise",
        "expert",
        "experience",
        "experiences",
        "skill",
        "skills",
        "career",
        "employment",
        "background",
        "resume",
        "cv",
        "blackbox",
        "black",
        "box",
        "kind",
        "kinds",
        "type",
        "types",
        "voices",  # wake/TTS asides occasionally leak into the question text
        "that",
        "has",
        "have",
        "had",
        "been",
        "being",
        "done",
        "doing",
        "ell",  # truncated "Tell" from wake-word clipping
    }
)

# Fine in semantic_query; bad as sole FTS terms (they drown org names like TAMMAN).
_FTS_SOFT = frozenset(
    {
        "work",
        "worked",
        "works",
        "working",
        "history",
        "job",
        "jobs",
        "role",
        "roles",
        "title",
        "titles",
        "information",
        "info",
        "details",
        "detail",
        "project",
        "projects",
    }
) | _FALLBACK_STOP

# T-A-M-M-A-N / "T A M M A N" spoken spelling → TAMMAN before tokenization.
_SPELLED_LETTERS_RE = re.compile(
    r"\b(?:[A-Za-z](?:-[A-Za-z]){2,}|[A-Za-z](?:\s+[A-Za-z]){2,})\b"
)

_ALLOWED_CLASSES = frozenset(
    {
        "resume",
        "cover_letter",
        "document",
        "clinical",
        "insurance",
        "tax",
        "invoice",
        "media",
        "credential",
    }
)

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


@dataclass
class RetrievalPlan:
    """Guided Ask retrieval plan produced before FTS/RAG."""

    intent: str = "general"
    subject_tokens: list[str] = field(default_factory=list)
    search_keywords: str = ""
    semantic_query: str = ""
    prefer_doc_classes: list[str] = field(default_factory=list)
    boost_terms: list[str] = field(default_factory=list)
    relevant_information: list[str] = field(default_factory=list)
    needs_clarification: bool = False
    clarify_question: str = ""
    acknowledgment: str = ""
    rationale: str = ""
    source: str = "llm"  # llm | fallback
    search_target: str = "rag"  # rag | web | both
    search_target_unsure: bool = False

    def as_status(self) -> dict[str, Any]:
        return asdict(self)


def plan_from_mapping(data: dict[str, Any] | None) -> RetrievalPlan | None:
    """Rebuild a prepared plan so Ask can reuse it instead of planning twice."""
    if not isinstance(data, dict) or not data:
        return None
    subject = data.get("subject_tokens") or []
    if not isinstance(subject, list):
        subject = [str(subject)]
    info = data.get("relevant_information") or []
    if not isinstance(info, list):
        info = [str(info)]
    prefer = data.get("prefer_doc_classes") or []
    if not isinstance(prefer, list):
        prefer = []
    boost = data.get("boost_terms") or []
    if not isinstance(boost, list):
        boost = []
    return RetrievalPlan(
        intent=str(data.get("intent") or "general").strip() or "general",
        subject_tokens=[str(t).strip() for t in subject if str(t).strip()],
        search_keywords=str(data.get("search_keywords") or "").strip(),
        semantic_query=str(data.get("semantic_query") or "").strip(),
        prefer_doc_classes=[str(c).strip() for c in prefer if str(c).strip()],
        boost_terms=[str(t).strip() for t in boost if str(t).strip()],
        relevant_information=[str(x).strip() for x in info if str(x).strip()],
        needs_clarification=bool(data.get("needs_clarification")),
        clarify_question=str(data.get("clarify_question") or "").strip()[:400],
        acknowledgment=str(data.get("acknowledgment") or "").strip()[:240],
        rationale=str(data.get("rationale") or "").strip()[:320],
        source=str(data.get("source") or "llm").strip() or "llm",
        search_target=_normalize_search_target(data.get("search_target")),
        search_target_unsure=_truthy(data.get("search_target_unsure")),
    )


def collapse_spelled_letters(text: str) -> str:
    """Collapse spoken/spelled orgs: ``T-A-M-M-A-N`` / ``T A M M A N`` → ``TAMMAN``."""

    def _join(match: re.Match[str]) -> str:
        return re.sub(r"[-\s]+", "", match.group(0))

    return _SPELLED_LETTERS_RE.sub(_join, text or "")


def _norm_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", collapse_spelled_letters(text or "").lower())


def flatten_subject_tokens(tokens: list[str] | None) -> list[str]:
    """Split multi-word subject entries; drop stopwords. ``john vincent`` → john, vincent."""
    out: list[str] = []
    for raw in tokens or []:
        for w in _norm_words(str(raw)):
            if len(w) < 2 or w in _FALLBACK_STOP:
                continue
            if w not in out:
                out.append(w)
    return out[:8]


def question_entity_tokens(question: str) -> list[str]:
    """Distinctive entities from the raw question (people, orgs like TAMMAN).

    Capitalized / ALLCAPS tokens are kept even when the LLM planner drops them.
    Soft facet words (work, history, …) are excluded — they belong in semantic
    query, not FTS, or org names get OR-drowned.
    """
    raw = collapse_spelled_letters(question or "")
    out: list[str] = []
    # Prefer proper-noun shaped tokens from the original casing.
    for m in re.finditer(r"\b([A-Z][A-Za-z0-9]{1,})\b", raw):
        w = m.group(1).lower()
        if w in _FTS_SOFT or len(w) < 2:
            continue
        if w not in out:
            out.append(w)
    # Also keep uncommon lowercase content tokens (e.g. pasted org names).
    for w in _norm_words(raw):
        if w in _FTS_SOFT or len(w) < 3:
            continue
        if w not in out:
            out.append(w)
    return out[:8]


def merge_question_entities(subject: list[str], question: str) -> list[str]:
    """Ensure planner subject still includes orgs/names stated in the question."""
    merged = list(flatten_subject_tokens(subject))
    for ent in question_entity_tokens(question):
        if ent not in merged:
            merged.append(ent)
    return merged[:8]


def plan_ask_retrieval_fallback(
    question: str,
    *,
    history_subjects: list[str] | None = None,
) -> RetrievalPlan:
    """Emergency plan when the LLM is down — subject tokens only."""
    subject = merge_question_entities([], question)
    if len(subject) < 2:
        for t in history_subjects or []:
            for w in flatten_subject_tokens([t]):
                if w not in subject:
                    subject.append(w)
            if len(subject) >= 4:
                break
    hard = [t for t in subject if t not in _FTS_SOFT] or subject
    keywords = " ".join(hard[:3]).strip() or (question or "").strip()
    return RetrievalPlan(
        intent="general",
        subject_tokens=subject,
        search_keywords=keywords,
        semantic_query=(question or "").strip() or keywords,
        prefer_doc_classes=[],
        boost_terms=[],
        relevant_information=[],
        needs_clarification=False,
        clarify_question="",
        acknowledgment="",
        rationale="Fallback: model plan unavailable; search subject tokens only.",
        source="fallback",
        search_target="rag",
        search_target_unsure=False,
    )


WEB_RAG_CLARIFY = "Do you wish me to search local files, the internet, or both?"
WEB_RAG_CLARIFY_PREVIOUS = "Do you want me to do a web search, a RAG search, or both?"


def is_search_choice_clarify(text: str) -> bool:
    """True when the assistant just asked where to search."""
    answer = str(text or "")
    return WEB_RAG_CLARIFY in answer or WEB_RAG_CLARIFY_PREVIOUS in answer

_SEARCH_TARGETS = frozenset({"rag", "web", "both"})


def _normalize_search_target(value: Any) -> str:
    text = str(value or "").strip().lower().replace("_", "-")
    aliases = {
        "files": "rag",
        "file": "rag",
        "rag-search": "rag",
        "web-search": "web",
        "internet": "web",
        "rag+web": "both",
        "web+rag": "both",
        "rag-web": "both",
    }
    text = aliases.get(text, text)
    return text if text in _SEARCH_TARGETS else "rag"


def parse_search_choice(text: str) -> str | None:
    """Read a follow-up answer to the web/RAG/both clarifying question."""
    words = set(_norm_words(text))
    if not words:
        return None
    if "both" in words:
        return "both"
    web = bool(words & {"web", "internet", "online", "website", "websites"})
    rag = bool(words & {"rag", "files", "file", "documents", "document", "local"})
    if web and rag:
        return "both"
    if web:
        return "web"
    if rag:
        return "rag"
    return None


_WEB_TARGET_WORDS = frozenset(
    {
        "news",
        "weather",
        "today",
        "latest",
        "current",
        "online",
        "internet",
        "website",
        "web",
        "price",
        "prices",
        "stock",
        "wikipedia",
        "adoption",
        "adopted",
        "adopters",
        "popularity",
        "statistics",
        "statistic",
        "census",
    }
)
_RAG_TARGET_WORDS = frozenset(
    {
        "file",
        "files",
        "filesystem",
        "invoice",
        "invoices",
        "resume",
        "document",
        "documents",
        "folder",
        "folders",
        "computer",
        "local",
        "picture",
        "pictures",
        "photo",
        "photos",
        "image",
        "images",
    }
)
_PERSON_NAME_RE = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z]+)+\b")
_PUBLIC_WEB_PHRASE_RE = re.compile(
    r"\b(?:history\s+of|adoption\s+of|market\s+share|how\s+popular)\b",
    re.IGNORECASE,
)


def _looks_like_person_ask(question: str) -> bool:
    text = question or ""
    if _PERSON_NAME_RE.search(text):
        return True
    return bool(re.search(r"\b(?:who\s+is|who's|resume|cv)\b", text, re.IGNORECASE))


def _looks_like_public_web_ask(question: str) -> bool:
    text = question or ""
    words = set(_norm_words(text))
    if words & {
        "adoption",
        "adopted",
        "adopters",
        "popularity",
        "statistics",
        "statistic",
        "census",
    }:
        return True
    return bool(_PUBLIC_WEB_PHRASE_RE.search(text))


def heuristic_search_target(question: str) -> tuple[str, bool]:
    """Guess web vs RAG when the planner omitted a target."""
    words = set(_norm_words(question))
    web = bool(words & _WEB_TARGET_WORDS) or _looks_like_public_web_ask(question)
    rag = bool(words & _RAG_TARGET_WORDS) or "my" in words or "filesystem" in words
    if "file" in words and "system" in words:
        rag = True
    if web and rag:
        return "both", False
    if web:
        return "web", False
    if rag:
        return "rag", False
    if _looks_like_public_web_ask(question) and not _looks_like_person_ask(question):
        return "web", False
    return "rag", True


def web_research_query(
    question: str,
    *,
    subject_tokens: list[str] | None = None,
    semantic_query: str = "",
) -> str:
    """Build the public web query from the asked question.

    File-planner semantic queries are for local embeddings. They can replace an
    asked facet such as adoption with a neighboring topic such as history.
    """
    asked = (question or "").strip()
    subjects = flatten_subject_tokens(subject_tokens)
    asked_words = _norm_words(asked)
    content = [
        word
        for word in asked_words
        if word not in _FALLBACK_STOP and word not in _FTS_SOFT
    ]
    entities = question_entity_tokens(asked)
    if asked and (entities or len(content) >= 2):
        return asked
    missing = [token for token in subjects if token not in asked_words]
    if missing:
        return f"{' '.join(missing)} {asked}".strip()
    planned = (semantic_query or "").strip()
    return planned or asked or " ".join(subjects)


_ACK_INTENT_RE = re.compile(
    r"\b(?:i['’]ll|i will|let me|looking up|look up|search(?:ing)?|check(?:ing)?|find(?:ing)?)\b",
    re.IGNORECASE,
)
_ACK_FACT_WORDS = frozenset(
    {
        "sunny",
        "rain",
        "raining",
        "cloudy",
        "snow",
        "snowing",
        "degrees",
        "currently",
        "fahrenheit",
        "celsius",
        "humidity",
        "forecast",
    }
)


def acknowledgment_restates(ack: str, question: str) -> bool:
    """True when the planner ack restates the lookup instead of answering it."""
    text = re.sub(r"\s+", " ", (ack or "").strip())
    if not text:
        return False
    asked = question or ""
    ack_nums = set(re.findall(r"\d+", text))
    asked_nums = set(re.findall(r"\d+", asked))
    if ack_nums - asked_nums:
        return False
    ack_words = {w.casefold() for w in re.findall(r"[A-Za-z']+", text)}
    asked_words = {w.casefold() for w in re.findall(r"[A-Za-z']+", asked)}
    if (ack_words & _ACK_FACT_WORDS) - asked_words:
        return False
    return bool(_ACK_INTENT_RE.search(text))


def spoken_acknowledgment(question: str, plan: RetrievalPlan | None = None) -> str:
    """Short spoken/text ack that restates the request without answering it."""
    if plan is not None and plan.needs_clarification:
        return (plan.clarify_question or "").strip()
    ack = ((plan.acknowledgment if plan is not None else "") or "").strip()
    if ack and acknowledgment_restates(ack, question):
        return ack[:240]
    cleaned = re.sub(r"\s+", " ", (question or "").strip()).rstrip(".?!")
    if not cleaned:
        return "What should I look up?"
    target = plan.search_target if plan is not None else "rag"
    if target == "web":
        return f"I'll search the web for {cleaned}."
    if target == "both":
        return f"I'll search your files and the web for {cleaned}."
    return f"I'll look through your files for {cleaned}."


plan_ask_retrieval_heuristic = plan_ask_retrieval_fallback


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value or "").strip().lower()
    return text in {"1", "true", "yes", "y", "on"}


def _content_terms(*chunks: str, limit: int = 8) -> list[str]:
    out: list[str] = []
    for chunk in chunks:
        for w in _norm_words(chunk):
            if len(w) < 3 or w in _FALLBACK_STOP:
                continue
            if w not in out:
                out.append(w)
            if len(out) >= limit:
                return out
    return out


def _is_prose_restatement(keywords: str, question: str, subject: list[str]) -> bool:
    """True when search_keywords are basically the user question (bad for FTS)."""
    kw = [w for w in _norm_words(keywords) if w not in _FALLBACK_STOP]
    if not kw:
        return True
    q = {w for w in _norm_words(question) if w not in _FALLBACK_STOP}
    kw_set = set(kw)
    # Restates the question, or is longer than a tight entity query.
    if kw_set and kw_set <= q and len(kw) > max(len(subject), 2):
        return True
    if len(kw) >= 4 and len(kw_set & q) >= 3:
        return True
    return False


def _build_fts_keywords(subject: list[str], llm_keywords: str, question: str) -> str:
    """Keep FTS short so SQLite uses AND (≤3 tokens) and entity match wins.

    Always re-merge question entities so org names (TAMMAN) are not dropped when
    the small planner emits ``john work history``.
    """
    subj = merge_question_entities(subject, question)
    hard = [t for t in subj if t not in _FTS_SOFT]
    if not hard:
        hard = list(subj[:3])
    # Prefer hard entities only for FTS (person + org), max 3 for AND mode.
    if not llm_keywords.strip() or _is_prose_restatement(llm_keywords, question, hard):
        return " ".join(hard[:3])
    extra = [
        w
        for w in _norm_words(llm_keywords)
        if w not in _FTS_SOFT and w not in hard
    ]
    parts = list(hard[:2])
    for w in extra:
        if len(parts) >= 3:
            break
        parts.append(w)
    # If LLM extras were all soft, fall back to hard entities alone.
    return " ".join(parts[:3] if parts else hard[:3])


def _build_semantic_query(
    subject: list[str],
    info: list[str],
    llm_semantic: str,
    question: str,
) -> str:
    lead = " ".join(subject)
    info_bits = [x for x in info if x][:3]
    if info_bits:
        return f"{lead} {' '.join(info_bits)}".strip()
    sem = (llm_semantic or "").strip()
    if sem and not _is_prose_restatement(sem, question, subject):
        return sem
    if sem:
        # Still useful as embedding text even if prose-like.
        return sem
    return (question or "").strip() or lead


def _parse_llm_plan(raw: str, fallback: RetrievalPlan) -> RetrievalPlan | None:
    text = (raw or "").strip()
    if not text:
        return None
    m = _JSON_RE.search(text)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    intent = str(data.get("intent") or "general").strip().lower() or "general"
    question = str(data.get("_question") or "")
    subject = flatten_subject_tokens(
        data.get("subject_tokens") or data.get("subject") or []
    )
    if not subject:
        subject = list(fallback.subject_tokens)
    # Never let the planner drop an org/person stated in the user question.
    subject = merge_question_entities(subject, question or " ".join(subject))

    info = (
        data.get("relevant_information")
        or data.get("relevant_evidence")
        or data.get("evidence")
        or []
    )
    if isinstance(info, str):
        info = [info]
    info = [str(x).strip() for x in info if str(x).strip()][:8]

    prefer_raw = data.get("prefer_doc_classes")
    if prefer_raw is None:
        prefer: list[str] = []
    else:
        prefer = [
            str(c).lower()
            for c in prefer_raw
            if str(c).lower() in _ALLOWED_CLASSES
        ]

    boost = data.get("boost_terms") or []
    if isinstance(boost, str):
        boost = _norm_words(boost)
    boost = [str(t).lower() for t in boost if str(t).strip()][:6]

    clarify = str(data.get("clarify_question") or data.get("follow_up") or "").strip()
    needs = _truthy(data.get("needs_clarification"))
    # Named subject + clear ask → never clarify away a usable search.
    if needs and len(subject) >= 2 and info:
        needs = False
        clarify = ""
    if needs and not clarify:
        clarify = (
            "What specifically should I look up — for example a person, "
            "topic, time range, or kind of fact?"
        )
    if needs and len(subject) < 2 and not info:
        return RetrievalPlan(
            intent="clarify",
            subject_tokens=subject,
            search_keywords="",
            semantic_query="",
            prefer_doc_classes=[],
            boost_terms=[],
            relevant_information=info,
            needs_clarification=True,
            clarify_question=clarify[:400],
            acknowledgment="",
            rationale=str(
                data.get("rationale") or "Need a clearer target before searching."
            ).strip()[:320],
            source="llm",
            search_target=_normalize_search_target(data.get("search_target")),
            search_target_unsure=_truthy(data.get("search_target_unsure")),
        )
    # Model asked to clarify but we have a subject — search instead.
    needs = False

    llm_kw = str(data.get("search_keywords") or "").strip()
    keywords = _build_fts_keywords(subject, llm_kw, question or " ".join(subject))
    semantic = _build_semantic_query(
        subject,
        info,
        str(data.get("semantic_query") or ""),
        question or llm_kw,
    )
    # If the question named an org/person, keep it visible in the embedding query.
    q_ents = question_entity_tokens(question)
    if q_ents and not any(e in semantic.lower() for e in q_ents if e not in _FTS_SOFT):
        semantic = f"{' '.join(q_ents)} {semantic}".strip()
    rationale = str(data.get("rationale") or "").strip()
    if not rationale and info:
        rationale = "Looking for: " + "; ".join(info[:3])
    if not rationale:
        rationale = fallback.rationale

    return RetrievalPlan(
        intent=intent[:64],
        subject_tokens=subject,
        search_keywords=keywords,
        semantic_query=semantic,
        prefer_doc_classes=prefer,
        boost_terms=boost,
        relevant_information=info,
        needs_clarification=False,
        clarify_question="",
        acknowledgment=(
            str(data.get("acknowledgment") or data.get("ack") or "").strip()[:240]
            if acknowledgment_restates(
                str(data.get("acknowledgment") or data.get("ack") or ""),
                question,
            )
            else ""
        ),
        rationale=rationale[:320],
        source="llm",
        search_target=_normalize_search_target(data.get("search_target")),
        search_target_unsure=_truthy(data.get("search_target_unsure"))
        or not str(data.get("search_target") or "").strip(),
    )


def plan_ask_retrieval(
    question: str,
    *,
    history_subjects: list[str] | None = None,
    llm_generate: Callable[..., str] | None = None,
    model: str | None = None,
    prompt_text: str | None = None,
) -> RetrievalPlan:
    """Plan Ask retrieval: information-first; FTS stays entity-short."""
    fallback = plan_ask_retrieval_fallback(question, history_subjects=history_subjects)
    if not llm_generate or not model or not prompt_text:
        return fallback
    try:
        rendered = prompt_text.replace("{{user_query}}", (question or "").strip())
        raw = llm_generate(
            model,
            rendered,
            options={"temperature": 0.0, "num_predict": 340},
            isolate=True,
            role="text",
            priority="high",
        )
        # Inject question into parse context for restatement detection.
        text = (raw or "").strip()
        m = _JSON_RE.search(text)
        if m:
            try:
                data = json.loads(m.group(0))
                if isinstance(data, dict):
                    data["_question"] = question
                    raw = json.dumps(data)
            except json.JSONDecodeError:
                pass
        parsed = _parse_llm_plan(raw, fallback)
        if parsed is None:
            return fallback
        # Final safety: keep question entities; FTS stays short/hard-entity.
        parsed.subject_tokens = merge_question_entities(
            parsed.subject_tokens, question
        ) or list(fallback.subject_tokens)
        parsed.search_keywords = _build_fts_keywords(
            parsed.subject_tokens,
            parsed.search_keywords,
            question,
        )
        if not parsed.semantic_query.strip():
            parsed.semantic_query = _build_semantic_query(
                parsed.subject_tokens,
                parsed.relevant_information,
                "",
                question,
            )
        return parsed
    except Exception:
        return fallback
