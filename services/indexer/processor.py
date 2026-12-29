from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from marvinos_common.config import Settings
from marvinos_common.db import (
    FileRecord,
    FSIRepository,
    segment_child_path,
    utc_now,
)
from marvinos_common.media import extract_media_metadata, media_summary, media_tags
from marvinos_common.ollama_client import OllamaClient
from marvinos_common.prompts import PromptLoader
from marvinos_common.util import (
    classify_content,
    detect_mime,
    extract_text,
    file_times,
    is_indexable,
    sha256_file,
    should_exclude,
)


def _drop_if_gone(path: Path, repo: FSIRepository, log: logging.Logger) -> bool:
    """Return True when the source file is gone and the index row was dropped."""
    if path.exists() and path.is_file():
        return False
    repo.mark_deleted(str(path))
    log.info("missing skip path=%s", path)
    return True


def process_path(
    path: Path,
    repo: FSIRepository,
    settings: Settings,
    ollama: OllamaClient,
    prompts: PromptLoader,
    log: logging.Logger,
    force: bool = False,
) -> None:
    from marvinos_common.db import is_segment_child_path, parent_path_from_segment

    # Segment children are DB-only; always reindex via the parent file.
    if is_segment_child_path(str(path)):
        parent = parent_path_from_segment(str(path))
        if parent:
            process_path(
                Path(parent),
                repo,
                settings,
                ollama,
                prompts,
                log,
                force=force,
            )
        return

    if should_exclude(
        path,
        settings.resolved_exclusions(),
        exclude_hidden=settings.exclude_hidden,
        path_prefixes=settings.resolved_exclusion_paths(),
    ):
        log.info(f"excluded skip path={path}")
        repo.mark_deleted(str(path))
        if settings.rag_enabled:
            repo.enqueue_job("rag_delete", str(path), {"reason": "excluded"})
        return

    if not is_indexable(path, settings.resolved_indexable_types()):
        log.info(f"unsupported type skip path={path}")
        repo.mark_deleted(str(path))
        if settings.rag_enabled:
            repo.enqueue_job("rag_delete", str(path), {"reason": "unsupported_type"})
        return

    if not path.exists() or not path.is_file():
        repo.mark_deleted(str(path))
        return

    try:
        st_size = path.stat().st_size
    except OSError as exc:
        raise RuntimeError(f"stat failed: {exc}") from exc

    mime = detect_mime(path)
    content_type = classify_content(path, mime)
    created, modified = file_times(path)
    root = _root_for(path, settings)
    existing = repo.get_by_path(str(path), include_deleted=True)

    # Always hash so change detection is content-based, not only mtime/size.
    digest = sha256_file(path)

    if (
        existing
        and not force
        and existing.deleted == 0
        and existing.sha256 == digest
        and existing.processing_status in ("indexed", "unchanged")
        and not _needs_content_refresh(existing)
        and not _image_still_needs_vision(existing, settings)
    ):
        existing.size = st_size
        existing.modified_time = modified
        existing.created_time = created or existing.created_time
        existing.processing_status = "unchanged"
        existing.deleted = 0
        if _drop_if_gone(path, repo, log):
            return
        repo.upsert_file(existing)
        if _drop_if_gone(path, repo, log):
            return
        log.info(f"unchanged hash path={path} sha256={digest[:12]}")
        return

    if existing and existing.sha256 and existing.sha256 != digest:
        log.info(
            f"hash changed path={path} old={existing.sha256[:12]} new={digest[:12]} — reindexing"
        )

    oversized = st_size > settings.max_file_size
    record = FileRecord(
        path=str(path),
        root=str(root),
        filename=path.name,
        extension=path.suffix.lstrip(".").lower(),
        mime_type=mime,
        size=st_size,
        created_time=created,
        modified_time=modified,
        sha256=digest,
        content_type=content_type,
        processing_status="processing",
        deleted=0,
        rag_status="pending" if content_type in ("text", "document") and not oversized else "skipped",
    )

    if existing and existing.qdrant_document_id:
        record.qdrant_document_id = existing.qdrant_document_id
        if content_type in ("text", "document") and not oversized:
            record.rag_status = "stale"

    try:
        if oversized:
            record.processing_error = "content skipped: exceeds MAX_FILE_SIZE (hash+metadata kept)"
            if content_type in ("image", "audio", "video"):
                _apply_media_metadata(record, path, content_type, log)
                _apply_media_keywords_cheap(record, path)
            else:
                _apply_keywords(record, path, content_type, "", ollama, prompts, settings, log)
                _apply_fact_card(record, path, "", ollama, prompts, settings, log)
            if (
                content_type == "image"
                and settings.vision_enabled
                and st_size <= int(settings.vision_max_image_bytes)
            ):
                record.processing_status = "pending_vision"
            else:
                record.processing_status = "indexed"
            record.indexed_at = utc_now()
            if _drop_if_gone(path, repo, log):
                return
            file_id = repo.upsert_file(record)
            if _drop_if_gone(path, repo, log):
                return
            log.info(f"indexed oversized path={path} type={content_type} id={file_id}")
            return

        if content_type in ("text", "document"):
            _index_text_with_segments(
                record=record,
                path=path,
                root=root,
                repo=repo,
                settings=settings,
                ollama=ollama,
                prompts=prompts,
                log=log,
            )
            return
        elif content_type in ("image", "audio", "video"):
            _apply_media_metadata(record, path, content_type, log)
            # Images/audio/video: skip LLM keywords/fact-card here. Vision pass
            # (images) or media tags already cover searchability; this was the
            # main local-GPU idle gap on PNG floods.
            _apply_media_keywords_cheap(record, path)
            _apply_media_fact_card_cheap(record, path)
            if content_type == "image" and settings.vision_enabled:
                record.processing_status = "pending_vision"
            else:
                record.processing_status = "indexed"

        record.processing_status = (
            "indexed"
            if record.processing_status != "pending_vision"
            else "pending_vision"
        )
        record.indexed_at = utc_now()
        if content_type != "document" or record.extracted_text:
            if not (
                record.processing_error
                and (
                    record.processing_error.startswith("no extractable text")
                    or record.processing_error.startswith("content skipped")
                )
            ):
                record.processing_error = None
        if _drop_if_gone(path, repo, log):
            return
        file_id = repo.upsert_file(record)
        if _drop_if_gone(path, repo, log):
            return
        if settings.rag_enabled and record.extracted_text:
            repo.enqueue_job("rag_index", str(path), {"file_id": file_id})
        log.info(f"indexed path={path} type={content_type} sha256={digest[:12]} id={file_id}")
    except Exception as exc:
        if _drop_if_gone(path, repo, log):
            return
        record.processing_status = "error"
        record.processing_error = str(exc)[:2000]
        repo.upsert_file(record)
        raise


def _index_text_with_segments(
    *,
    record: FileRecord,
    path: Path,
    root: Path,
    repo: FSIRepository,
    settings: Settings,
    ollama: OllamaClient,
    prompts: PromptLoader,
    log: logging.Logger,
) -> None:
    """One parent file row + many segment children; merge attributed lines onto parent."""
    from marvinos_common.yaml_doc import FactLine, parse_fact_lines, split_text_segments

    segment_chars = max(4_000, int(getattr(settings, "text_segment_chars", 50_000) or 50_000))
    max_segments = max(1, int(getattr(settings, "max_text_segments", 40) or 40))
    total_budget = segment_chars * max_segments
    # Prefer the larger of legacy max_text_chars and segment budget so we never
    # silently shrink coverage when upgrading.
    total_budget = max(total_budget, int(settings.max_text_chars or 0))

    text = extract_text(path, total_budget) or ""
    if not text and path.suffix.lower() == ".ppt":
        from marvinos_common.office_client import owner_text

        text = owner_text(str(path), total_budget)
    record.extracted_text = text or None
    record.parent_id = None
    record.part_index = None
    record.rag_status = "pending" if text else "skipped"

    # Cross-user local + cross-peer SHA-256 reuse: if any known file (any user on
    # this host or a linked peer) already has summary/keywords/fact_card for this
    # exact content hash, copy them and skip all Ollama LLM calls.
    if record.sha256 and text:
        reused_src = None
        donor = repo.find_text_donor_by_sha256(record.sha256)
        if donor and donor.summary:
            record.summary = donor.summary
            record.tags = donor.tags
            record.fact_card = donor.fact_card
            record.summary_prompt_version = donor.summary_prompt_version
            reused_src = f"local:{donor.path}"
        else:
            try:
                from marvinos_common.peer_hash import lookup_peer_hash

                hit = lookup_peer_hash(record.sha256, parts="text")
                t_data = (hit or {}).get("text") if isinstance(hit, dict) else None
                if isinstance(t_data, dict) and t_data.get("summary"):
                    record.summary = str(t_data["summary"])
                    if t_data.get("tags"):
                        record.tags = str(t_data["tags"])
                    if t_data.get("fact_card"):
                        record.fact_card = str(t_data["fact_card"])
                    if t_data.get("summary_prompt_version"):
                        record.summary_prompt_version = str(t_data["summary_prompt_version"])
                    reused_src = f"peer:{hit.get('_peer_url', '')}"
            except Exception as exc:  # noqa: BLE001
                log.debug("peer text hash reuse failed path=%s err=%s", path, exc)
        if reused_src:
            record.processing_status = "indexed"
            record.indexed_at = utc_now()
            record.processing_error = None
            if _drop_if_gone(path, repo, log):
                return
            file_id = repo.upsert_file(record)
            if _drop_if_gone(path, repo, log):
                return
            if settings.rag_enabled and record.extracted_text:
                repo.enqueue_job("rag_index", str(path), {"file_id": file_id})
            log.info(
                "indexed path=%s type=%s sha256=%s id=%s (reused text from %s; no LLM)",
                path,
                record.content_type,
                record.sha256[:12],
                file_id,
                reused_src,
            )
            return

    if text:
        summary, prompt_version = _summarize(text, path, ollama, prompts, settings, log)
        record.summary = summary
        record.summary_prompt_version = prompt_version
    elif record.content_type == "document":
        record.processing_error = "no extractable text (unsupported or empty document)"

    _apply_keywords(
        record,
        path,
        record.content_type,
        text or "",
        ollama,
        prompts,
        settings,
        log,
    )

    segments = split_text_segments(text, segment_chars, max_segments) if text else []
    if not segments and text:
        segments = [text[:segment_chars]]

    # Provisional parent row so children can reference parent_id.
    record.fact_card = _deterministic_fact_card(record, path, segments[0] if segments else "")
    # Stamp segment_count so unchanged-hash refresh logic recognizes segmented cards.
    if record.fact_card and "segment_count:" not in record.fact_card.lower():
        record.fact_card = record.fact_card.replace(
            "fact_card_version:",
            f"segment_count: {max(1, len(segments))}\nfact_card_version:",
            1,
        )
    record.processing_status = "indexed"
    record.indexed_at = utc_now()
    if text and not (
        record.processing_error
        and record.processing_error.startswith("no extractable text")
    ):
        record.processing_error = None
    if _drop_if_gone(path, repo, log):
        return
    parent_id = repo.upsert_file(record)
    if _drop_if_gone(path, repo, log):
        return
    record.id = parent_id

    merged_lines: list[FactLine] = []
    seen_line: set[str] = set()
    subjects: list[str] = []
    keywords = [t for t in _parse_tag_list(record.tags) if t and ":" not in t]
    document_date = record.document_date or ""
    summaries: list[str] = []
    versions: list[str] = []

    if record.summary:
        summaries.append(record.summary)

    for idx, seg in enumerate(segments):
        child = FileRecord(
            path=segment_child_path(str(path), idx),
            root=str(root),
            filename=f"{path.name}#part-{idx}",
            extension=record.extension,
            mime_type=record.mime_type,
            size=len(seg.encode("utf-8", errors="ignore")),
            created_time=record.created_time,
            modified_time=record.modified_time,
            sha256=record.sha256,
            content_type=record.content_type,
            extracted_text=seg,
            summary=None,
            tags=record.tags,
            parent_id=parent_id,
            part_index=idx,
            processing_status="indexed",
            indexed_at=utc_now(),
            rag_status="skipped",
            deleted=0,
        )
        _apply_fact_card(
            child,
            path,
            seg,
            ollama,
            prompts,
            settings,
            log,
            segment_count=1,
            max_chunks=12,
        )
        if child.summary:
            summaries.append(child.summary)
        if child.document_date and not document_date:
            document_date = child.document_date
        card_l = (child.fact_card or "").lower()
        if "fact_card_version: llm-v3" in card_l:
            versions.append("llm-v3")
        elif "fact_card_version: seed-v3" in card_l:
            versions.append("seed-v3")
        for line in parse_fact_lines(child.fact_card or ""):
            key = f"{line.kind}|{line.text.lower()}"
            if key in seen_line:
                continue
            seen_line.add(key)
            merged_lines.append(line)
            for sub in line.subjects:
                if sub and sub.lower() not in {s.lower() for s in subjects}:
                    subjects.append(sub)
        for kw in _parse_tag_list(child.tags):
            if kw and ":" not in kw and kw.lower() not in {k.lower() for k in keywords}:
                keywords.append(kw)
        if _drop_if_gone(path, repo, log):
            return
        repo.upsert_file(child)

    # Drop stale higher-index segments after shrink.
    repo.delete_segments_from(parent_id, len(segments))

    attributed = [ln.to_yaml() for ln in merged_lines[:500]]
    summary = (record.summary or "").strip()
    if not summary and summaries:
        summary = " ".join(dict.fromkeys(summaries))[:800]
    version = "llm-v3" if "llm-v3" in versions else "seed-v3"
    people = [
        s
        for s in subjects
        if " " in s or (s[:1].isupper() if s else False)
    ]
    orgs = [s for s in subjects if s not in people]

    record.document_date = document_date or None
    record.fact_card = _format_document_yaml(
        path=path,
        content_type=record.content_type,
        modified_time=record.modified_time or "",
        document_date=document_date or "",
        subjects=subjects,
        people=people,
        orgs=orgs,
        roles=[],
        skills=[],
        locations=[],
        dates=[],
        topics=[],
        keywords=keywords[:32],
        summary=summary[:800],
        facts=[],
        text=text or "",
        attributed_lines=attributed
        or [
            f"- subjects: [{subjects[0] if subjects else path.stem}] | kind: fact | text: {(summary or 'no attributed facts yet')[:512]}"
        ],
        version=version,
        segment_count=max(1, len(segments)),
        max_chunks=max(40, min(120, max(1, len(segments)) * 3)),
    )
    record.processing_status = "indexed"
    record.indexed_at = utc_now()
    if _drop_if_gone(path, repo, log):
        return
    repo.upsert_file(record)
    if _drop_if_gone(path, repo, log):
        return

    if settings.rag_enabled and record.extracted_text:
        repo.enqueue_job("rag_index", str(path), {"file_id": parent_id})
    log.info(
        f"indexed path={path} type={record.content_type} "
        f"segments={len(segments)} lines={len(attributed)} "
        f"sha256={(record.sha256 or '')[:12]} id={parent_id}"
    )


def _apply_media_metadata(
    record: FileRecord,
    path: Path,
    content_type: str,
    log: logging.Logger,
) -> None:
    meta = extract_media_metadata(path, content_type)
    tags = media_tags(meta)
    summary = media_summary(meta)
    record.tags = json.dumps(tags)
    if summary:
        record.summary = summary
    if content_type == "image":
        bits = []
        if meta.get("format"):
            bits.append(str(meta["format"]))
        if meta.get("width") and meta.get("height"):
            bits.append(f"{meta['width']}x{meta['height']}")
        if meta.get("mode"):
            bits.append(str(meta["mode"]))
        record.image_description = " ".join(bits) if bits else summary
    log.info(f"media metadata path={path} summary={summary!r}")


def _apply_media_keywords_cheap(record: FileRecord, path: Path) -> None:
    """Filename + media tags only — no Ollama round-trip."""
    existing = _parse_tag_list(record.tags)
    parts = [p.lower() for p in re.split(r"[^a-zA-Z0-9]+", path.stem) if len(p) >= 3]
    merged: list[str] = []
    seen: set[str] = set()
    for tag in [*existing, *parts]:
        key = tag.lower()
        if not key or key in seen or key in _PROMPT_LEAK_TAGS:
            continue
        seen.add(key)
        merged.append(tag if ":" in tag else key)
    record.tags = json.dumps(merged[:48])


def _apply_media_fact_card_cheap(record: FileRecord, path: Path) -> None:
    """Deterministic fact card from media summary — no Ollama round-trip."""
    from marvinos_common.yaml_doc import format_fact_line

    summary = (record.summary or record.image_description or path.name).strip()
    subject = path.stem.replace("_", " ").replace("-", " ").strip()[:80] or path.name
    keywords = [t for t in _parse_tag_list(record.tags) if t and ":" not in t][:24]
    line = format_fact_line(
        [subject],
        "fact",
        (summary or "media file")[:512],
    )
    record.fact_card = "\n".join(
        [
            f"subjects: {subject}",
            f"keywords: {', '.join(keywords)}" if keywords else "keywords:",
            f"summary: {summary[:400]}",
            line,
        ]
    )


# Tags/summaries often leaked from older prompts that named the product.
_PROMPT_LEAK_TAGS = frozenset(
    {
        "marvinos",
        "marvin",
        "marvino",
        "fitlab",
        "fitlab-core",
        "file-intelligence",
        "local-file-intelligence",
    }
)


def _grounding_blob(*parts: str) -> str:
    return "\n".join(p for p in parts if p).lower()


def _is_grounded(keyword: str, blob: str) -> bool:
    """Require keyword (or close variant) to appear in the grounding blob."""
    k = keyword.lower().strip()
    if len(k) < 2:
        return False
    blob = blob.lower()
    variants = {
        k,
        k.replace("-", " "),
        k.replace("_", " "),
        k.replace("-", ""),
        k.replace("_", ""),
    }
    blob_compact = re.sub(r"[^a-z0-9]+", "", blob)
    for cand in variants:
        if cand and cand in blob:
            return True
        compact = re.sub(r"[^a-z0-9]+", "", cand)
        if len(compact) >= 3 and compact in blob_compact:
            return True
    return False


def _is_leak_tag(tag: str) -> bool:
    compact = re.sub(r"[^a-z0-9]+", "", tag.lower())
    return any(
        leak.replace("-", "") in compact or compact == leak.replace("-", "")
        for leak in _PROMPT_LEAK_TAGS
    )


def _source_grounding_blob(filename: str, path: str, text: str, extra: str = "") -> str:
    """Grounding evidence that must not include LLM-written summaries."""
    return _grounding_blob(filename, path, text, extra)


def _fallback_summary(path: Path, text: str) -> str:
    excerpt = " ".join((text or "").split())[:180]
    if excerpt:
        return f"{path.name}: {excerpt}"
    return f"{path.suffix.lstrip('.') or 'file'} named {path.name}"


def _sanitize_summary(summary: str, path: Path, text: str, log: logging.Logger) -> str:
    """Drop summaries that invent prompt-leak brand names absent from the source."""
    summary = (summary or "").strip()
    if not summary:
        return ""
    source = _source_grounding_blob(path.name, str(path), text)
    for leak in _PROMPT_LEAK_TAGS:
        if _is_grounded(leak, summary) and not _is_grounded(leak, source):
            log.info(f"summary discarded for ungrounded leak={leak} path={path}")
            return _fallback_summary(path, text)
    return summary


def _parse_tag_list(raw_tags: str | None) -> list[str]:
    if not raw_tags:
        return []
    try:
        parsed = json.loads(raw_tags)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed]


def _apply_keywords(
    record: FileRecord,
    path: Path,
    content_type: str,
    text: str,
    ollama: OllamaClient,
    prompts: PromptLoader,
    settings: Settings,
    log: logging.Logger,
) -> None:
    # Never ground keywords against LLM summary — that was how "marvinos" leaked.
    extra = ""
    if content_type in ("image", "audio", "video"):
        extra = record.image_description or ""
    source_blob = _source_grounding_blob(path.name, str(path), text, extra)
    # Leak tags require filename/content only (no media description needed, but OK if real).
    leak_blob = _source_grounding_blob(path.name, str(path), text)

    summary_for_prompt = record.summary or record.image_description or ""
    keywords = _generate_keywords(
        filename=path.name,
        content_type=content_type,
        summary=summary_for_prompt,
        content=text,
        ollama=ollama,
        prompts=prompts,
        settings=settings,
        log=log,
    )

    def _keep_keyword(kw: str) -> bool:
        if _is_leak_tag(kw):
            return _is_grounded(kw, leak_blob)
        return _is_grounded(kw, source_blob)

    keywords = [kw for kw in keywords if _keep_keyword(kw)]

    existing = _parse_tag_list(record.tags)
    kept: list[str] = []
    seen: set[str] = set()
    for tag in existing:
        key = tag.lower()
        if key in seen:
            continue
        if ":" in tag:
            kept.append(tag)
            seen.add(key)
            continue
        if _keep_keyword(tag):
            kept.append(tag)
            seen.add(key)
    for kw in keywords:
        key = kw.lower()
        if key not in seen:
            kept.append(kw)
            seen.add(key)
    record.tags = json.dumps(kept)


def _generate_keywords(
    filename: str,
    content_type: str,
    summary: str,
    content: str,
    ollama: OllamaClient,
    prompts: PromptLoader,
    settings: Settings,
    log: logging.Logger,
) -> list[str]:
    excerpt = (content or "")[:8000]
    try:
        prompt, _version = prompts.render(
            "keywords.txt",
            filename=filename,
            content_type=content_type,
            document_summary=summary or "",
            document_content=excerpt or summary or filename,
            user_query="",
        )
        raw = ollama.generate(
            settings.summary_model,
            prompt,
            options={"temperature": 0.1, "num_predict": 128},
            isolate=True,
        )
        return _parse_keyword_list(raw)
    except Exception as exc:
        log.info(f"keyword generation failed file={filename} err={exc}")
        # Fallback: token-ish keywords from filename
        parts = re.split(r"[^a-zA-Z0-9]+", Path(filename).stem)
        return [p.lower() for p in parts if len(p) >= 3][:8]


def _parse_keyword_list(raw: str) -> list[str]:
    text = raw.strip()
    match = re.search(r"\[[\s\S]*\]", text)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, list):
                out = []
                for item in data:
                    s = str(item).strip().lower()
                    s = re.sub(r"[^a-z0-9_\-\s]", "", s).strip()
                    if 2 <= len(s) <= 48:
                        out.append(s.replace(" ", "-") if " " in s else s)
                return out[:20]
        except json.JSONDecodeError:
            pass
    # Fallback: split lines/commas
    tokens = re.split(r"[\n,]+", text)
    out = []
    for tok in tokens:
        s = re.sub(r"[^a-z0-9_\-]", "", tok.strip().lower())
        if 2 <= len(s) <= 48:
            out.append(s)
    return out[:20]


def _has_keyword_tags(existing: FileRecord) -> bool:
    for tag in _parse_tag_list(existing.tags):
        if tag and ":" not in tag:
            return True
    return False


def _has_ungrounded_leak_tags(existing: FileRecord) -> bool:
    """True if prompt-leak brand tags were stored without appearing in the file."""
    leak_blob = _source_grounding_blob(
        existing.filename or "",
        existing.path or "",
        existing.extracted_text or "",
    )
    for tag in _parse_tag_list(existing.tags):
        if not tag or ":" in tag:
            continue
        if _is_leak_tag(tag) and not _is_grounded(tag, leak_blob):
            return True
    return False


def _has_polluted_leak_summary(existing: FileRecord) -> bool:
    """True if summary invents prompt-leak brands absent from filename/content."""
    summary = existing.summary or ""
    if not summary:
        return False
    leak_blob = _source_grounding_blob(
        existing.filename or "",
        existing.path or "",
        existing.extracted_text or "",
    )
    for leak in _PROMPT_LEAK_TAGS:
        if _is_grounded(leak, summary) and not _is_grounded(leak, leak_blob):
            return True
    return False


def _fact_card_is_structured(fact_card: str | None) -> bool:
    """True when card is LLM-enriched subject-attributed YAML (v3)."""
    card = (fact_card or "").lower()
    return (
        "fact_card_version: llm-v3" in card
        and "[[section:lines]]" in card
        and "subjects: [" in card
    )


def _image_still_needs_vision(existing: FileRecord, settings: Settings) -> bool:
    """Stub image captions are unfinished vision work, even if the row says indexed."""
    if not settings.vision_enabled or existing.content_type != "image":
        return False
    size = int(existing.size or 0)
    if size > int(settings.vision_max_image_bytes):
        return False
    from marvinos_common.vision_text import is_real_vision_description

    return not is_real_vision_description(existing.image_description)


def _needs_content_refresh(existing: FileRecord) -> bool:
    """Re-extract documents/media that were previously incomplete or polluted."""
    if existing.content_type == "document" and not existing.extracted_text:
        return True
    if existing.content_type == "text" and not existing.extracted_text and not existing.summary:
        return True
    if existing.content_type in ("image", "audio", "video") and not existing.tags:
        return True
    if not existing.sha256:
        return True
    if not _has_keyword_tags(existing):
        return True
    if not _fact_card_is_structured(existing.fact_card):
        return True
    # Multi-segment coverage: refresh large pre-segment cards, and anything
    # that looks like it hit the old single-pass extract ceiling (~200k).
    if existing.content_type in ("text", "document") and existing.extracted_text:
        card = (existing.fact_card or "").lower()
        extract_len = len(existing.extracted_text)
        if "segment_count:" not in card and extract_len >= 45_000:
            return True
        if extract_len >= 199_000 and "segment_count:" not in card:
            return True
    if _has_ungrounded_leak_tags(existing):
        return True
    if _has_polluted_leak_summary(existing):
        return True
    return False


_DATE_RE = re.compile(
    r"\b(?:(?:19|20)\d{2}[-/\.](?:0?[1-9]|1[0-2])[-/\.](?:0?[1-9]|[12]\d|3[01])|"
    r"(?:0?[1-9]|1[0-2])[-/\.](?:0?[1-9]|[12]\d|3[01])[-/\.](?:19|20)\d{2}|"
    r"(?:19|20)\d{2})\b"
)


def _guess_document_date(path: Path, text: str) -> str:
    blob = f"{path.name}\n{(text or '')[:4000]}"
    matches = _DATE_RE.findall(blob)
    if not matches:
        return ""
    matches = sorted(matches, key=lambda m: (-len(m), m))
    return matches[0]


def _csv_grounded(raw: str, blob: str) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;\n]+", raw or ""):
        item = part.strip().strip("- ").strip()
        if len(item) < 2 or len(item) > 120:
            continue
        key = item.lower()
        if key in seen:
            continue
        if _is_leak_tag(item) and not _is_grounded(item, blob):
            continue
        if " " in item:
            if not (
                _is_grounded(item, blob)
                or all(len(t) < 3 or _is_grounded(t, blob) for t in item.split())
            ):
                continue
        elif not _is_grounded(item, blob):
            continue
        seen.add(key)
        items.append(item)
    return items[:24]


def _join_csv(items: list[str]) -> str:
    return ", ".join(items) if items else ""


def _slug_subject(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:64]


def _build_attributed_lines(
    *,
    subjects: list[str],
    people: list[str],
    orgs: list[str],
    roles: list[str],
    skills: list[str],
    locations: list[str],
    dates: list[str],
    topics: list[str],
    keywords: list[str],
    facts: list[str],
    llm_lines: list | None = None,
) -> list[str]:
    from marvinos_common.yaml_doc import FactLine, format_fact_line

    out: list[str] = []
    seen: set[str] = set()

    def _add(subs: list[str], kind: str, text: str) -> None:
        subs = [s for s in subs if s]
        text = (text or "").strip()
        if not subs or not text:
            return
        key = f"{kind}|{text.lower()}"
        if key in seen:
            return
        seen.add(key)
        out.append(format_fact_line(subs, kind, text[:512]))

    primary = subjects[:] or people[:] or orgs[:]
    if not primary and keywords:
        # Fall back to a synthetic subject from distinctive keywords.
        primary = [" ".join(keywords[:2])]

    for line in llm_lines or []:
        if isinstance(line, FactLine):
            _add(line.subjects, line.kind, line.text)
        elif isinstance(line, dict):
            _add(list(line.get("subjects") or []), str(line.get("kind") or "fact"), str(line.get("text") or ""))

    # Deterministic attribution from structured bags onto known subjects.
    for person in people:
        _add([person], "person", person)
        for role in roles:
            _add([person], "role", role)
        for skill in skills:
            _add([person], "skill", skill)
        for loc in locations:
            _add([person], "location", loc)
        for fact in facts:
            # Multi-subject if fact also mentions an org.
            subs = [person]
            for org in orgs:
                if org.lower() in fact.lower() and org not in subs:
                    subs.append(org)
            _add(subs, "fact", fact)

    for org in orgs:
        _add([org], "org", org)
        for fact in facts:
            if org.lower() in fact.lower():
                _add([org], "fact", fact)

    if not people and not orgs and primary:
        sub = primary[0]
        for role in roles:
            _add([sub], "role", role)
        for skill in skills:
            _add([sub], "skill", skill)
        for fact in facts:
            _add([sub], "fact", fact)
        for topic in topics:
            _add([sub], "topic", topic)
        for kw in keywords[:12]:
            _add([sub], "keyword", kw)

    # Only keep dated EVENT lines (text must say what happened). Never promote a
    # bare document revision stamp ("12.28.2025", "2008") into a person fact.
    for d in dates[:8]:
        text = (d or "").strip()
        if not text or not primary:
            continue
        from marvinos_common.yaml_doc import is_bare_date_text

        if is_bare_date_text(text):
            continue
        _add([primary[0]], "date", text)

    return out[:120]


def _format_document_yaml(
    *,
    path: Path,
    content_type: str,
    modified_time: str,
    document_date: str,
    subjects: list[str],
    people: list[str],
    orgs: list[str],
    roles: list[str],
    skills: list[str],
    locations: list[str],
    dates: list[str],
    topics: list[str],
    keywords: list[str],
    summary: str,
    facts: list[str],
    text: str,
    attributed_lines: list[str] | None = None,
    version: str = "llm-v3",
    segment_count: int = 1,
    max_chunks: int = 80,
) -> str:
    from marvinos_common.yaml_doc import chunk_text_for_yaml

    subject_list = subjects[:] or people[:] + orgs[:]
    # Keep unique subjects preserving order.
    seen_sub: set[str] = set()
    uniq_subjects: list[str] = []
    for s in subject_list:
        key = s.lower()
        if key in seen_sub:
            continue
        seen_sub.add(key)
        uniq_subjects.append(s)

    lines = attributed_lines or _build_attributed_lines(
        subjects=uniq_subjects,
        people=people,
        orgs=orgs,
        roles=roles,
        skills=skills,
        locations=locations,
        dates=dates,
        topics=topics,
        keywords=keywords,
        facts=facts,
    )

    identity = "\n".join(
        [
            f"fact_card_version: {version}",
            f"filename: {path.name}",
            f"path: {path}",
            f"content_type: {content_type}",
            f"modified_time: {modified_time or ''}",
            f"document_date: {document_date or ''}",
            f"segment_count: {max(1, int(segment_count))}",
            f"subjects: {_join_csv(uniq_subjects)}",
            f"keywords: {_join_csv(keywords)}",
            f"summary: {(summary or '').replace(chr(10), ' ').strip()}",
        ]
    )
    parts = [
        "[[section:identity]]",
        identity,
        "",
        "[[section:lines]]",
        "\n".join(lines) if lines else "- subjects: [document] | kind: fact | text: no attributed facts yet",
    ]
    # Keep chunks for FTS/reprocess, but Ask context prefers [[section:lines]].
    for idx, chunk in enumerate(
        chunk_text_for_yaml(text, chunk_chars=1200, max_chunks=max_chunks)
    ):
        chunk_subjects = _join_csv(uniq_subjects[:3]) if uniq_subjects else ""
        parts.extend(
            [
                "",
                f"[[section:chunk:{idx}]]",
                f"subjects: [{chunk_subjects}]" if chunk_subjects else "subjects: []",
                chunk.strip(),
            ]
        )
    return "\n".join(parts).strip() + "\n"


def _deterministic_fact_card(record: FileRecord, path: Path, text: str) -> str:
    tags = [t for t in _parse_tag_list(record.tags) if t and ":" not in t]
    document_date = record.document_date or _guess_document_date(path, text)
    return _format_document_yaml(
        path=path,
        content_type=record.content_type,
        modified_time=record.modified_time or "",
        document_date=document_date,
        subjects=[],
        people=[],
        orgs=[],
        roles=[],
        skills=[],
        locations=[],
        dates=[],
        topics=[],
        keywords=tags[:16],
        summary=(record.summary or record.image_description or "")[:600],
        facts=[],
        text=text or "",
        version="seed-v3",
    )


def _facts_grounded(raw: str, blob: str) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[;\n]+", raw or ""):
        item = part.strip().strip("- ").strip()
        if len(item) < 8 or len(item) > 240:
            continue
        key = item.lower()
        if key in seen:
            continue
        tokens = [t for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9_\-]{2,}", item) if len(t) >= 3][:8]
        if not tokens:
            continue
        if not any(_is_grounded(t, blob) for t in tokens):
            continue
        if any(_is_leak_tag(t) and not _is_grounded(t, blob) for t in tokens):
            continue
        seen.add(key)
        items.append(item)
    return items[:40]


def _ground_fact_lines(lines: list, allowed_subjects: list[str], blob: str) -> list:
    """Keep lines whose subjects are allowed and text is grounded."""
    from marvinos_common.yaml_doc import FactLine

    allowed = {s.lower(): s for s in allowed_subjects}
    out: list[FactLine] = []
    for line in lines:
        if not isinstance(line, FactLine):
            continue
        resolved: list[str] = []
        for sub in line.subjects:
            key = sub.lower()
            if key in allowed:
                resolved.append(allowed[key])
                continue
            # Fuzzy: subject contained in an allowed name or vice versa.
            for ak, av in allowed.items():
                if key in ak or ak in key:
                    resolved.append(av)
                    break
        if not resolved:
            continue
        text = (line.text or "").strip()
        if len(text) < 2:
            continue
        # Text must be grounded unless kind is person/org name echo.
        if line.kind not in {"person", "org"}:
            tokens = [t for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9_\-]{2,}", text) if len(t) >= 3][:6]
            if tokens and not any(_is_grounded(t, blob) for t in tokens):
                continue
        out.append(FactLine(subjects=resolved, kind=line.kind or "fact", text=text[:512]))
    return out[:100]


def _apply_fact_card(
    record: FileRecord,
    path: Path,
    text: str,
    ollama: OllamaClient,
    prompts: PromptLoader,
    settings: Settings,
    log: logging.Logger,
    *,
    segment_count: int = 1,
    max_chunks: int = 40,
) -> None:
    from marvinos_common.yaml_doc import parse_llm_attributed_output

    source_blob = _source_grounding_blob(
        path.name,
        str(path),
        text,
        record.image_description or "",
    )
    document_date = _guess_document_date(path, text)
    keywords = [t for t in _parse_tag_list(record.tags) if t and ":" not in t]
    people: list[str] = []
    orgs: list[str] = []
    roles: list[str] = []
    skills: list[str] = []
    locations: list[str] = []
    # document_date is file metadata only — never seed it as a person event date.
    dates: list[str] = []
    topics: list[str] = []
    facts: list[str] = []
    subjects: list[str] = []
    llm_lines: list = []
    summary = (record.summary or record.image_description or "").strip()
    version = "seed-v3"

    try:
        prompt, _version = prompts.render(
            "fact_card.txt",
            filename=path.name,
            path=str(path),
            content_type=record.content_type,
            modified_time=record.modified_time or "",
            summary=summary,
            keywords=", ".join(keywords),
            document_content=(text or summary or path.name)[: settings.max_summary_chars],
        )
        raw = ollama.generate(
            settings.summary_model,
            prompt,
            options={"temperature": 0.0, "num_predict": 1200},
            isolate=True,
        )
        subjects_raw, parsed_lines, meta = parse_llm_attributed_output(raw)
        subjects = _csv_grounded(", ".join(subjects_raw), source_blob)
        # Also accept people/orgs listed only in subjects.
        for sub in subjects:
            # Heuristic split: multi-word capitalized-ish names stay people; short tokens may be orgs.
            if " " in sub or sub[:1].isupper():
                if sub not in people:
                    people.append(sub)
            elif sub not in orgs and sub not in people:
                orgs.append(sub)

        kw_extra = _csv_grounded(meta.get("keywords", ""), source_blob)
        for kw in kw_extra:
            if kw.lower() not in {k.lower() for k in keywords}:
                keywords.append(kw)
        for sub in subjects:
            # Subject names should also be searchable keywords.
            bits = [b for b in re.split(r"[^a-zA-Z0-9]+", sub) if len(b) >= 3]
            for b in bits:
                if b.lower() not in {k.lower() for k in keywords}:
                    keywords.append(b.lower())

        doc_date = (meta.get("document_date") or "").strip()
        if doc_date and _is_grounded(doc_date, source_blob):
            document_date = doc_date
        llm_summary = _sanitize_summary(meta.get("summary", ""), path, text, log)
        if llm_summary:
            summary = llm_summary

        llm_lines = _ground_fact_lines(parsed_lines, subjects or people or orgs, source_blob)
        from marvinos_common.yaml_doc import is_document_revision_date_line

        llm_lines = [
            ln
            for ln in llm_lines
            if not is_document_revision_date_line(ln, document_date)
        ]
        # Derive bags from lines for deterministic fill.
        for ln in llm_lines:
            if ln.kind == "role":
                roles.append(ln.text)
            elif ln.kind == "skill":
                skills.append(ln.text)
            elif ln.kind == "location":
                locations.append(ln.text)
            elif ln.kind == "fact":
                facts.append(ln.text)
            elif ln.kind == "topic":
                topics.append(ln.text)
            elif ln.kind == "date":
                from marvinos_common.yaml_doc import is_bare_date_text

                # Keep only dated events with wording; skip revision stamps.
                if not ln.text or is_bare_date_text(ln.text):
                    continue
                doc_norm = re.sub(r"\s+", "", (document_date or "").lower())
                text_norm = re.sub(r"\s+", "", ln.text.lower())
                if doc_norm and text_norm == doc_norm:
                    continue
                dates.append(ln.text)
        # Resumes often bury City, ST in the contact header without kind=location.
        try:
            from marvinos_common.yaml_doc import (
                looks_like_resume_doc,
                looks_like_vendor_doc,
                extract_resume_header_locations,
                FactLine,
            )

            if looks_like_resume_doc(path.name, str(path)) and not looks_like_vendor_doc(
                path.name, str(path)
            ):
                existing = {x.strip().lower() for x in locations}
                for place in extract_resume_header_locations(
                    f"{summary}\n{text or ''}", limit=3
                ):
                    if place.lower() in existing:
                        continue
                    locations.append(place)
                    existing.add(place.lower())
                    subj = (subjects or people or ["document"])[:3]
                    llm_lines.append(
                        FactLine(subjects=list(subj), kind="location", text=place)
                    )
        except Exception:
            pass
        version = "llm-v3"
    except FileNotFoundError:
        log.info("fact_card.txt missing; using deterministic attributed YAML")
    except Exception as exc:
        log.info(f"fact card generation failed path={path} err={exc}")

    attributed = _build_attributed_lines(
        subjects=subjects or people or orgs,
        people=people,
        orgs=orgs,
        roles=list(dict.fromkeys(roles)),
        skills=list(dict.fromkeys(skills)),
        locations=list(dict.fromkeys(locations)),
        dates=dates,
        topics=list(dict.fromkeys(topics)),
        keywords=keywords,
        facts=list(dict.fromkeys(facts)),
        llm_lines=llm_lines,
    )

    record.document_date = document_date or None
    record.fact_card = _format_document_yaml(
        path=path,
        content_type=record.content_type,
        modified_time=record.modified_time or "",
        document_date=document_date,
        subjects=subjects or people or orgs,
        people=people,
        orgs=orgs,
        roles=list(dict.fromkeys(roles))[:16],
        skills=list(dict.fromkeys(skills))[:24],
        locations=list(dict.fromkeys(locations))[:12],
        dates=dates[:16],
        topics=list(dict.fromkeys(topics))[:16],
        keywords=keywords[:24],
        summary=summary[:800],
        facts=list(dict.fromkeys(facts))[:40],
        text=text or "",
        attributed_lines=attributed,
        version=version,
        segment_count=segment_count,
        max_chunks=max_chunks,
    )
    if not record.fact_card.strip():
        record.fact_card = _deterministic_fact_card(record, path, text)


def _summarize(
    text: str,
    path: Path,
    ollama: OllamaClient,
    prompts: PromptLoader,
    settings: Settings,
    log: logging.Logger,
) -> tuple[str, str]:
    clipped = text[: settings.max_summary_chars]
    prompt, version = prompts.render(
        "text_summary.txt",
        document_content=clipped,
        user_query="",
    )
    try:
        summary = ollama.generate(
            settings.summary_model,
            prompt,
            options={"temperature": 0.1, "num_predict": 256},
            isolate=True,
        )
        summary = _sanitize_summary(summary[:4000], path, text, log)
        return summary, version
    except Exception as exc:
        log.info(f"summarization failed err={exc}")
        return _fallback_summary(path, text), version


def _root_for(path: Path, settings: Settings) -> Path:
    for root in settings.resolved_scan_roots():
        try:
            path.resolve().relative_to(root.resolve() if root.exists() else root)
            return root
        except Exception:
            continue
    return path.parent
