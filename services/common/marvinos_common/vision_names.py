"""Keep user-assigned Vision names on indexed photos after rename or re-vision."""

from __future__ import annotations

import json
import re
from typing import Any

from marvinos_common.db import FSIRepository

_NAME_PREFIX = "vision_name:"


def _parse_tags(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return [part.strip() for part in text.split(",") if part.strip()]
    if isinstance(data, list):
        return [str(item).strip() for item in data if str(item).strip()]
    return []


def _strip_name_lines(card: str) -> str:
    kept = [
        line
        for line in (card or "").splitlines()
        if not line.strip().lower().startswith(_NAME_PREFIX)
    ]
    return "\n".join(kept).rstrip()


def apply_stored_names_to_file(
    repo: FSIRepository,
    file_id: int,
    names: dict[str, str] | None = None,
) -> bool:
    """Stamp current cluster names into tags and the fact card. Returns True if saved."""
    rec = repo.get_by_id(int(file_id))
    if rec is None or rec.deleted:
        return False
    entities = repo.list_visual_entities_for_file(int(file_id))
    if names is None:
        names = repo.list_visual_entity_names()
    current = []
    for ent in entities:
        name = names.get(str(ent.get("entity_id") or ""))
        if name and name not in current:
            current.append(name)
    tags = _parse_tags(rec.tags)
    previous = [
        line.split(":", 1)[1].strip()
        for line in (rec.fact_card or "").splitlines()
        if line.strip().lower().startswith(_NAME_PREFIX) and ":" in line
    ]
    for old in previous:
        if old and old not in current:
            tags = [tag for tag in tags if tag != old]
    for name in current:
        if name not in tags:
            tags.append(name)
    card = _strip_name_lines(rec.fact_card or "")
    if current:
        extra = "\n".join(f"{_NAME_PREFIX} {name}" for name in current)
        card = f"{card}\n{extra}".strip() if card else extra
    new_tags = json.dumps(tags)
    if (rec.fact_card or "") == card and (rec.tags or "") == new_tags:
        return False
    rec.fact_card = card or rec.fact_card
    rec.tags = new_tags
    repo.upsert_file(rec)
    return True


def rewrite_merged_entity_ids(
    repo: FSIRepository,
    *,
    canonical_id: str,
    merged_ids: list[str],
    file_ids: list[int],
) -> list[str]:
    """Replace merged cluster IDs in tags and fact cards, then restamp names."""
    paths: list[str] = []
    replacements = [(old, canonical_id) for old in merged_ids if old and old != canonical_id]
    names = repo.list_visual_entity_names()
    for file_id in file_ids:
        rec = repo.get_by_id(int(file_id))
        if rec is None or rec.deleted:
            continue
        tags = _parse_tags(rec.tags)
        card = rec.fact_card or ""
        changed = False
        new_tags = []
        for tag in tags:
            next_tag = tag
            for old, new in replacements:
                if next_tag == old:
                    next_tag = new
            if next_tag not in new_tags:
                new_tags.append(next_tag)
            if next_tag != tag:
                changed = True
        for old, new in replacements:
            next_card, n = re.subn(
                rf"(?<![A-Za-z0-9_]){re.escape(old)}(?![A-Za-z0-9_])",
                new,
                card,
            )
            if n:
                card = next_card
                changed = True
        if changed:
            rec.tags = json.dumps(new_tags)
            rec.fact_card = card
            repo.upsert_file(rec)
        apply_stored_names_to_file(repo, int(file_id), names=names)
        paths.append(rec.path)
    return paths


def rewrite_split_entity_ids(
    repo: FSIRepository,
    *,
    from_id: str,
    moved: list[dict[str, Any]],
) -> list[str]:
    """Point split photos at their new cluster IDs, then restamp names."""
    by_file: dict[int, list[dict[str, Any]]] = {}
    for item in moved:
        by_file.setdefault(int(item["file_id"]), []).append(item)
    paths: list[str] = []
    for file_id, items in by_file.items():
        rec = repo.get_by_id(int(file_id))
        if rec is None or rec.deleted:
            continue
        remaining = {
            str(ent.get("entity_id") or "")
            for ent in repo.list_visual_entities_for_file(int(file_id))
        }
        tags = _parse_tags(rec.tags)
        card = rec.fact_card or ""
        changed = False
        if from_id not in remaining:
            new_ids = []
            for item in items:
                nid = str(item.get("entity_id") or "")
                if nid and nid not in new_ids:
                    new_ids.append(nid)
            replacement = new_ids[0] if new_ids else ""
            new_tags = []
            for tag in tags:
                next_tag = replacement if tag == from_id and replacement else tag
                if next_tag not in new_tags:
                    new_tags.append(next_tag)
                if next_tag != tag:
                    changed = True
            tags = new_tags
            if replacement:
                next_card, n = re.subn(
                    rf"(?<![A-Za-z0-9_]){re.escape(from_id)}(?![A-Za-z0-9_])",
                    replacement,
                    card,
                )
                if n:
                    card = next_card
                    changed = True
            for nid in new_ids:
                if nid not in tags:
                    tags.append(nid)
                    changed = True
        if changed:
            rec.tags = json.dumps(tags)
            rec.fact_card = card
            repo.upsert_file(rec)
        apply_stored_names_to_file(repo, int(file_id))
        paths.append(rec.path)
    return paths


def apply_stored_names_for_entity(repo: FSIRepository, entity_id: str) -> list[str]:
    """Re-stamp every live photo that contains this cluster. Returns those paths."""
    paths: list[str] = []
    for rec in repo.files_sharing_entity_ids([entity_id], limit=10_000):
        if rec.id:
            apply_stored_names_to_file(repo, int(rec.id))
            paths.append(rec.path)
    return paths
