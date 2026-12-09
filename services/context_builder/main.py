from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from marvinos_common.config import get_settings
from marvinos_common.db import FSIRepository
from marvinos_common.util import extract_text, setup_logging
from marvinos_common.yaml_doc import (
    DatedFact,
    identity_stub_from_card,
    query_tokens,
    reconcile_dated_facts,
    record_recency_key,
    select_attributed_lines,
    split_yaml_sections,
)

settings = get_settings()
settings.ensure_dirs()
log = setup_logging(settings.logs_dir, "context_builder")
repo = FSIRepository(settings.db_path)

app = FastAPI(title="MarvinOS Context Builder", version="0.1.0")


class ContextRequest(BaseModel):
    user_query: str
    document_ids: list[int] = Field(default_factory=list)
    paths: list[str] = Field(default_factory=list)
    max_chars: int = 24_000
    include_excerpts: bool = False
    excerpt_chars: int = 800
    select_yaml_parts: bool = True
    lines_only: bool = True
    subject_tokens: list[str] = Field(default_factory=list)
    max_lines_per_doc: int = 60


class ContextDocument(BaseModel):
    id: int | None
    path: str
    filename: str
    content: str
    truncated: bool = False
    selected_sections: list[str] = Field(default_factory=list)
    line_count: int = 0


class ContextResponse(BaseModel):
    documents: list[ContextDocument]
    assembled_context: str
    total_chars: int
    total_lines: int = 0


def _allowed(path: Path) -> bool:
    for root in settings.resolved_scan_roots():
        try:
            path.resolve().relative_to(root.resolve() if root.exists() else root)
            return True
        except Exception:
            continue
    return False


def _card_block(rec: Any) -> str:
    card = (getattr(rec, "fact_card", None) or "").strip()
    if card:
        return card
    tags = []
    try:
        import json

        raw = getattr(rec, "tags", None)
        if raw:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(parsed, list):
                tags = [str(t) for t in parsed if t and ":" not in str(t)][:12]
    except Exception:
        tags = []
    subject = Path(rec.filename or "document").stem.replace(".", " ").replace("_", " ")
    return (
        "[[section:identity]]\n"
        f"fact_card_version: seed-v3\n"
        f"filename: {rec.filename}\n"
        f"path: {rec.path}\n"
        f"subjects: {subject}\n"
        f"keywords: {', '.join(tags)}\n"
        f"summary: {(rec.summary or rec.image_description or '')[:500]}\n"
        "\n[[section:lines]]\n"
        f"- subjects: [{subject}] | kind: fact | text: {(rec.summary or 'no summary')[:512]}\n"
    )


def _legacy_lines_from_v2(yaml_text: str) -> str:
    """Best-effort bridge: turn old entities/facts/chunks into attributed lines."""
    import re

    sections = {s.section_id: s.body for s in split_yaml_sections(yaml_text)}
    people: list[str] = []
    orgs: list[str] = []
    skills: list[str] = []
    roles: list[str] = []
    facts: list[str] = []
    identity = sections.get("identity") or ""
    filename = ""
    summary = ""
    for row in identity.splitlines():
        if ":" not in row:
            continue
        key, value = row.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key == "filename":
            filename = value
        elif key == "summary":
            summary = value
        elif key == "subjects" and value:
            people = [v.strip() for v in value.split(",") if v.strip()] or people
    for row in (sections.get("entities") or "").splitlines():
        if ":" not in row:
            continue
        key, value = row.split(":", 1)
        key = key.strip().lower()
        vals = [v.strip() for v in value.split(",") if v.strip()]
        if key == "people" and vals:
            people = vals
        elif key == "orgs" and vals:
            orgs = vals
        elif key == "skills" and vals:
            skills = vals
        elif key == "roles" and vals:
            roles = vals
    for row in (sections.get("facts") or "").splitlines():
        item = row.strip().lstrip("- ").strip()
        if item and item != "-":
            facts.append(item)

    if not people:
        stem = Path(filename or "document").stem
        stem = re.sub(r"(?i)resume|cv|curriculum|vitae", " ", stem)
        stem = re.sub(r"[._\-]+", " ", stem).strip()
        stem = re.sub(r"\b\d{1,4}\b", " ", stem).strip()
        stem = re.sub(r"\s+", " ", stem).strip(" .")
        if stem and len(stem) >= 3:
            people = [stem.title() if stem.islower() else stem]

    chunk_blob = "\n".join(
        body for sid, body in sections.items() if sid.startswith("chunk:")
    )
    mine_blob = f"{summary}\n{chunk_blob}"
    if not skills:
        skill_block = ""
        for match in re.finditer(
            r"(?is)\btechnical\s+skills\b(?!\s+include)\s*:?\s*(.+?)(?:\n\n|professional\s+experience|work\s+experience|education\b|$)",
            mine_blob,
        ):
            skill_block = match.group(1)
            break
        if skill_block:
            for cat in re.finditer(
                r"(?i)\b(Operating Systems|Virtualization|Storage|Networking|Automation(?:/Scripting)?|"
                r"Monitoring|CI/CD Tools|Web Servers|Cloud Services|Backup Solutions|Languages|Tools|"
                r"Frameworks|Databases|Platforms)\s*:\s*",
                skill_block,
            ):
                start = cat.end()
                next_cat = re.search(
                    r"(?i)\b(?:Operating Systems|Virtualization|Storage|Networking|Automation(?:/Scripting)?|"
                    r"Monitoring|CI/CD Tools|Web Servers|Cloud Services|Backup Solutions|Languages|Tools|"
                    r"Frameworks|Databases|Platforms)\s*:",
                    skill_block[start:],
                )
                end = start + next_cat.start() if next_cat else len(skill_block)
                vals = re.sub(r"\s+", " ", skill_block[start:end]).strip(" .,;")
                if vals:
                    skills.append(f"{cat.group(1).strip()}: {vals[:200]}")
            if not skills:
                cleaned = re.sub(r"\s+", " ", skill_block).strip()[:400]
                if cleaned:
                    skills.append(cleaned)
        if not skills:
            for match in re.finditer(
                r"(?is)(?:technical\s+)?skills\s+include\s+(.+?)(?:\.|$)",
                mine_blob,
            ):
                cleaned = re.sub(r"\s+", " ", match.group(1)).strip(" .,;")
                if cleaned:
                    skills.append(cleaned[:300])
                    break
    if not roles:
        for match in re.finditer(
            r"(?i)\b((?:principal|senior|lead|staff)?\s*(?:devops|sre|software|systems|application\s+support)?\s*(?:engineer|manager|owner/operator|owner))\b",
            mine_blob,
        ):
            role = re.sub(r"\s+", " ", match.group(1)).strip()
            if role and role.lower() not in {r.lower() for r in roles}:
                roles.append(role)
            if len(roles) >= 12:
                break
    if not facts and summary:
        facts.append(summary[:512])

    primary = people[:1] or orgs[:1] or ["document"]
    lines: list[str] = []
    for p in people[:8]:
        lines.append(f"- subjects: [{p}] | kind: person | text: {p}")
    for o in orgs[:8]:
        lines.append(f"- subjects: [{o}] | kind: org | text: {o}")
    for r in roles[:16]:
        lines.append(f"- subjects: [{primary[0]}] | kind: role | text: {r}")
    seen_skills: set[str] = set()
    for s in skills:
        key = s.lower()
        if key in seen_skills:
            continue
        seen_skills.add(key)
        lines.append(f"- subjects: [{primary[0]}] | kind: skill | text: {s}")
        if len(seen_skills) >= 48:
            break
    for f in facts[:12]:
        lines.append(f"- subjects: [{primary[0]}] | kind: fact | text: {f}")
    if not lines:
        return yaml_text
    return (
        f"[[section:identity]]\n{identity}\n\n"
        f"[[section:lines]]\n" + "\n".join(lines) + "\n"
    )


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok"}


@app.post("/build", response_model=ContextResponse)
def build(req: ContextRequest) -> ContextResponse:
    records = []
    for doc_id in req.document_ids:
        rec = repo.get_by_id(doc_id)
        if rec:
            records.append(rec)
    for path in req.paths:
        rec = repo.get_by_path(path)
        if rec and rec not in records:
            records.append(rec)
        elif not rec:
            p = Path(path)
            if p.exists() and _allowed(p):
                from marvinos_common.db import FileRecord

                records.append(
                    FileRecord(id=None, path=str(p), filename=p.name, root=str(p.parent))
                )

    if not records:
        raise HTTPException(status_code=404, detail="No documents found")

    subject_tokens = req.subject_tokens or query_tokens(req.user_query)
    # Shared budget across many docs so we can pack lots of attributed lines.
    global_budget = req.max_chars
    per_doc_chars = max(400, global_budget // max(1, min(len(records), 12)))
    per_doc_lines = max(8, req.max_lines_per_doc)

    # Newer documents first: updated resumes / notes win the context budget.
    records = sorted(records, key=record_recency_key, reverse=True)

    docs: list[ContextDocument] = []
    assembled_parts: list[str] = []
    total_lines = 0
    used_chars = 0

    if req.lines_only and req.select_yaml_parts:
        # Phase 1: collect attributed lines per doc (no packing yet).
        dated: list[DatedFact] = []
        stubs: list[tuple[Any, str]] = []  # (rec, stub content)
        for rec in records:
            path = Path(rec.path)
            # DB-backed cards are allowed even if SCAN_ROOTS later narrowed
            # (e.g. vision sandbox only). Only disk reads need the allowlist.
            full_yaml = _card_block(rec)
            if "[[section:lines]]" not in full_yaml and (
                "[[section:entities]]" in full_yaml or "[[section:facts]]" in full_yaml
            ):
                full_yaml = _legacy_lines_from_v2(full_yaml)

            lines, _yaml_rows = select_attributed_lines(
                full_yaml,
                req.user_query,
                subject_tokens=subject_tokens,
                max_lines=max(per_doc_lines, 200),
                # Keep full attributed line text; global budget still caps docs.
                max_chars=max(per_doc_chars, global_budget),
                filename=rec.filename,
                path=rec.path,
            )
            if lines:
                for ln in lines:
                    dated.append(
                        DatedFact(
                            line=ln,
                            path=rec.path,
                            filename=rec.filename,
                            document_date=getattr(rec, "document_date", None),
                            modified_time=getattr(rec, "modified_time", None),
                            content_text=full_yaml,
                        )
                    )
            elif not subject_tokens:
                # No subject filter (listing-style): keep a compact identity stub.
                # When a subject WAS asked, never stub another person's whole bio
                # just because their keywords mentioned the subject.
                stub = identity_stub_from_card(
                    full_yaml,
                    filename=rec.filename,
                    path=rec.path,
                    modified_time=getattr(rec, "modified_time", None),
                    document_date=getattr(rec, "document_date", None),
                    summary=getattr(rec, "summary", None),
                    max_chars=min(900, per_doc_chars),
                )
                stubs.append((rec, stub))

        # Phase 2: newer docs win on exact duplicates / singular contradictions.
        kept = reconcile_dated_facts(dated)
        by_path: dict[str, list[DatedFact]] = {}
        for it in kept:
            by_path.setdefault(it.path, []).append(it)

        # Phase 3: emit newest sources first (records already recency-sorted).
        for rec in records:
            remain = global_budget - used_chars
            if remain < 200:
                break
            path_key = rec.path
            items = by_path.get(path_key) or []
            if items:
                yaml_rows = [it.line.to_yaml() for it in items]
                # Pack under remaining budget.
                packed: list[str] = []
                size = 0
                for row in yaml_rows:
                    if size and size + len(row) + 1 > remain - 180:
                        break
                    packed.append(row)
                    size += len(row) + 1
                if not packed:
                    continue
                line_count = len(packed)
                total_lines += line_count
                content = (
                    f"### Source: {rec.filename}\n"
                    f"Path: {rec.path}\n"
                    f"Modified: {getattr(rec, 'modified_time', None) or 'unknown'}\n"
                    f"Document revision/date (file metadata — not a life event): {getattr(rec, 'document_date', None) or 'unknown'}\n"
                    f"Attributed lines: {line_count}\n\n"
                    f"```yaml\n" + "\n".join(packed) + "\n```"
                )
                selected_sections = ["lines"]
                truncated = len(packed) < len(yaml_rows)
            else:
                stub = next((s for r, s in stubs if r.path == path_key), None)
                if not stub:
                    continue
                content = stub[:remain]
                line_count = 0
                selected_sections = ["identity"]
                truncated = True

            if used_chars + len(content) > global_budget:
                content = content[: max(0, global_budget - used_chars)]
                truncated = True

            docs.append(
                ContextDocument(
                    id=rec.id,
                    path=rec.path,
                    filename=rec.filename,
                    content=content,
                    truncated=truncated,
                    selected_sections=selected_sections,
                    line_count=line_count,
                )
            )
            assembled_parts.append(content)
            used_chars += len(content) + 2

        assembled = "\n\n".join(assembled_parts)
        if len(assembled) > req.max_chars:
            assembled = assembled[: req.max_chars]
        return ContextResponse(
            documents=docs,
            assembled_context=assembled,
            total_chars=len(assembled),
            total_lines=total_lines,
        )

    for rec in records:
        path = Path(rec.path)
        # DB cards OK outside current SCAN_ROOTS; allowlist only for disk I/O.

        full_yaml = _card_block(rec)
        if "[[section:lines]]" not in full_yaml and (
            "[[section:entities]]" in full_yaml or "[[section:facts]]" in full_yaml
        ):
            full_yaml = _legacy_lines_from_v2(full_yaml)

        remain = global_budget - used_chars
        if remain < 200:
            break
        doc_budget = min(per_doc_chars, remain)

        yaml_body = full_yaml[:doc_budget]
        selected_sections = [s.section_id for s in split_yaml_sections(full_yaml)]
        truncated = len(full_yaml) > doc_budget
        content = (
            f"### Source: {rec.filename}\n"
            f"Path: {rec.path}\n"
            f"YAML sections used: {', '.join(selected_sections) or 'all'}\n\n"
            f"```yaml\n{yaml_body.rstrip()}\n```"
        )

        if req.include_excerpts and path.exists() and _allowed(path):
            text = rec.extracted_text or ""
            if not text:
                try:
                    text = extract_text(path, settings.max_text_chars) or ""
                except Exception:
                    text = ""
            if text:
                content = f"{content}\n\nExcerpt:\n{text[: req.excerpt_chars]}"

        if used_chars + len(content) > global_budget:
            content = content[: max(0, global_budget - used_chars)]
            truncated = True

        docs.append(
            ContextDocument(
                id=rec.id,
                path=rec.path,
                filename=rec.filename,
                content=content,
                truncated=truncated,
                selected_sections=selected_sections,
                line_count=0,
            )
        )
        assembled_parts.append(content)
        used_chars += len(content) + 2

    assembled = "\n\n".join(assembled_parts)
    if len(assembled) > req.max_chars:
        assembled = assembled[: req.max_chars]
    return ContextResponse(
        documents=docs,
        assembled_context=assembled,
        total_chars=len(assembled),
        total_lines=total_lines,
    )
