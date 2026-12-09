"""One-time migration: re-derive person/object entities with learned embeddings.

Pixel-feature entity embeddings produced false cross-photo matches, so every
stored person/object entity is discarded and rebuilt from the image itself:

* people: YuNet + SFace are re-run on the image (fresh boxes and embeddings);
* objects: the stored box and label from the legacy row are re-embedded with CLIP
  (the LLM is NOT re-run, so captions and tags are unchanged);
* each affected file's ``fact_card`` is regenerated with the new entity IDs, and
  its vision sidecar is rewritten so a later re-import does not restore old IDs.

Usage (stop vision-indexer first so nothing else writes entities):

    python reentity.py --dry-run --limit 20   # report only, no writes
    python reentity.py --apply                # snapshot legacy rows, then migrate

``--apply`` is resumable: the legacy snapshot is taken once, and files already in
``visual_entity_migration`` are skipped on the next run.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from marvinos_common.config import get_settings
from marvinos_common.db import FSIRepository, utc_now
from marvinos_common.sidecar import sidecar_path_for, write_vision_sidecar
from marvinos_common.util import setup_logging
from marvinos_common.yaml_doc import format_fact_line

from entities import (
    DetectedEntity,
    clip_embeddings,
    detect_faces,
    mint_entity_id,
    object_embedding_available,
)
from main import _filename_people, _format_image_fact_card, _split_fact_sentences

log = logging.getLogger("reentity")

LEGACY_TABLE = "visual_entities_legacy_v1"
MIGRATION_TABLE = "visual_entity_migration"
_OLD_ID_RE = re.compile(r"\b(?:person|object)_[0-9a-f]{10}\b")
_LINE_RE = re.compile(r"^- subjects: \[(?P<subj>[^\]]*)\] \| kind: (?P<kind>\w+) \| text: (?P<text>.*)$")


def _ensure_tables(repo: FSIRepository) -> None:
    with repo.connect() as conn:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {MIGRATION_TABLE} (
                file_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL,
                detail TEXT,
                updated_at TEXT
            )
            """
        )


def _snapshot_and_clear_legacy(repo: FSIRepository) -> int:
    """Copy person/object rows (without the old pixel vectors) and delete them. Once only."""
    with repo.connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (LEGACY_TABLE,)
        ).fetchone()
        if exists:
            return 0
        conn.execute(
            f"""
            CREATE TABLE {LEGACY_TABLE} AS
            SELECT file_id, entity_id, kind, label, bbox, quality
            FROM visual_entities
            WHERE kind IN ('person', 'object')
            """
        )
        copied = conn.execute(f"SELECT COUNT(*) FROM {LEGACY_TABLE}").fetchone()[0]
        conn.execute("DELETE FROM visual_entities WHERE kind IN ('person', 'object')")
        log.info("legacy snapshot rows=%s cleared visual_entities person/object rows", copied)
        return int(copied)


def _legacy_targets(repo: FSIRepository, limit: int | None, file_id: int | None) -> list[int]:
    with repo.connect() as conn:
        has_legacy = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (LEGACY_TABLE,)
        ).fetchone()
        if has_legacy:
            sql = (
                f"SELECT DISTINCT file_id FROM {LEGACY_TABLE} "
                f"WHERE file_id NOT IN (SELECT file_id FROM {MIGRATION_TABLE} WHERE status = 'done')"
            )
        else:
            sql = (
                "SELECT DISTINCT file_id FROM visual_entities WHERE kind IN ('person','object')"
            )
        params: list[Any] = []
        if file_id is not None:
            sql += " AND file_id = ?"
            params.append(file_id)
        sql += " ORDER BY file_id"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        return [int(r[0]) for r in conn.execute(sql, params).fetchall()]


def _legacy_rows(repo: FSIRepository, file_id: int) -> list[dict[str, Any]]:
    with repo.connect() as conn:
        has_legacy = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (LEGACY_TABLE,)
        ).fetchone()
        table = LEGACY_TABLE if has_legacy else "visual_entities"
        rows = conn.execute(
            f"SELECT entity_id, kind, label, bbox, quality FROM {table} "
            "WHERE file_id = ? AND kind IN ('person','object') ORDER BY rowid",
            (file_id,),
        ).fetchall()
    out = []
    for r in rows:
        bbox = None
        if r["bbox"]:
            try:
                bbox = json.loads(r["bbox"])
            except json.JSONDecodeError:
                bbox = None
        out.append(
            {
                "old_id": r["entity_id"],
                "kind": r["kind"],
                "label": r["label"],
                "bbox": bbox,
                "quality": float(r["quality"] or 0.0),
            }
        )
    return out


def _object_entities(path: Path, legacy: list[dict[str, Any]]) -> list[DetectedEntity]:
    """Re-embed legacy object boxes with CLIP. Returns [] if the object model is missing."""
    rows = [r for r in legacy if r["kind"] == "object"]
    if not rows:
        return []
    try:
        img = Image.open(path).convert("RGB")
    except Exception as exc:
        log.info("image open failed path=%s err=%s", path, exc)
        return []
    w, h = img.size
    crops: list[Image.Image] = []
    keep: list[dict[str, Any]] = []
    for r in rows:
        bbox = r["bbox"]
        if not bbox or len(bbox) != 4:
            continue
        x, y, bw, bh = (float(v) for v in bbox)
        x0, y0 = int(x * w), int(y * h)
        x1, y1 = int((x + bw) * w), int((y + bh) * h)
        if x1 - x0 < 8 or y1 - y0 < 8:
            continue
        crops.append(img.crop((x0, y0, x1, y1)))
        keep.append(r)
    if not crops:
        return []
    embs = clip_embeddings(crops)
    if embs is None:
        raise RuntimeError("CLIP model unavailable; refusing to write object entities")
    return [
        DetectedEntity(
            kind="object",
            label=str(r["label"] or "unidentified object")[:160],
            bbox=[float(v) for v in r["bbox"]],
            embedding=emb,
            quality=float(r["quality"]),
            unknown=True,
        )
        for r, emb in zip(keep, embs)
    ]


def _resolve(repo: FSIRepository, file_id: int, ents: list[DetectedEntity], settings) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    for ent in ents:
        threshold = (
            settings.face_match_threshold if ent.kind == "person" else settings.object_match_threshold
        )
        matched = repo.match_visual_entity(
            ent.kind, ent.embedding, threshold=threshold, exclude_file_id=file_id
        )
        entity_id = matched[0] if matched else mint_entity_id(ent.kind, ent.embedding)
        resolved.append(
            {
                "entity_id": entity_id,
                "kind": ent.kind,
                "label": ent.label,
                "bbox": ent.bbox,
                "embedding": ent.embedding,
                "quality": ent.quality,
            }
        )
    return resolved


def _rebuild_card(rec, resolved: list[dict[str, Any]]) -> str:
    """Regenerate the fact card, keeping non-entity known-label lines from the old card."""
    description = rec.image_description or rec.summary or ""
    name_subjects = _filename_people(rec.filename)
    entity_ids = list(dict.fromkeys(e["entity_id"] for e in resolved))
    subjects = list(dict.fromkeys(entity_ids + name_subjects))
    primary = subjects[:1] or name_subjects[:1] or [Path(rec.filename).stem or "image"]

    old_known: list[str] = []
    if rec.fact_card and "[[section:lines]]" in rec.fact_card:
        body = rec.fact_card.split("[[section:lines]]", 1)[1]
        for raw in body.splitlines():
            m = _LINE_RE.match(raw.strip())
            if not m or m.group("kind") != "topic":
                continue
            text = m.group("text")
            if text.startswith("unidentified object"):
                continue
            old_known.append(text)

    lines: list[str] = []
    for sentence in _split_fact_sentences(description):
        lines.append(format_fact_line(primary, "fact", sentence[:512]))
    for name in name_subjects:
        lines.append(format_fact_line([name], "person", name))
    for e in resolved:
        lines.append(
            format_fact_line(
                [e["entity_id"]],
                "person" if e["kind"] == "person" else "topic",
                e["label"],
            )
        )
    for text in old_known[:12]:
        lines.append(format_fact_line(primary, "topic", text[:200]))

    try:
        keywords = [t for t in json.loads(rec.tags or "[]") if isinstance(t, str)]
    except json.JSONDecodeError:
        keywords = []
    return _format_image_fact_card(
        path=Path(rec.path),
        filename=rec.filename,
        content_type=rec.content_type,
        modified_time=rec.modified_time or "",
        subjects=subjects,
        keywords=keywords,
        summary=description,
        lines=lines,
        version="llm-v3",
    )


def migrate_file(repo: FSIRepository, settings, file_id: int, *, apply: bool) -> dict[str, Any]:
    rec = repo.get_by_id(file_id)
    if rec is None or rec.deleted:
        return {"file_id": file_id, "status": "skipped", "detail": "missing or deleted"}
    path = Path(rec.path)
    if not path.is_file():
        return {"file_id": file_id, "status": "skipped", "detail": "file not on disk"}

    legacy = _legacy_rows(repo, file_id)
    old_ids = {r["old_id"] for r in legacy}
    faces = detect_faces(path) if rec.content_type == "image" else []
    objects = _object_entities(path, legacy)
    resolved = _resolve(repo, file_id, faces + objects, settings)

    new_card = _rebuild_card(rec, resolved)
    summary = {
        "file_id": file_id,
        "status": "done" if apply else "dry-run",
        "old_entities": len(legacy),
        "new_faces": len(faces),
        "new_objects": len(objects),
        "old_ids": sorted(old_ids)[:6],
        "new_ids": sorted({e["entity_id"] for e in resolved})[:6],
        "entity_refs_in_card": len(_OLD_ID_RE.findall(new_card)),
    }
    if not apply:
        return summary

    repo.replace_visual_entities(file_id, resolved)
    rec.fact_card = new_card
    rec.updated_at = utc_now()
    repo.upsert_file(rec)
    if rec.sha256 and path.is_file():
        try:
            target = sidecar_path_for(path)
            repo.mark_self_write(str(target), ttl_seconds=60.0)
            write_vision_sidecar(
                path,
                sha256=rec.sha256,
                model=settings.vision_model,
                image_description=rec.image_description or "",
                summary=rec.summary or rec.image_description or "",
                tags=json.loads(rec.tags or "[]"),
                fact_card=new_card,
                vision_prompt_version=rec.vision_prompt_version,
            )
        except Exception as exc:
            summary["detail"] = f"sidecar write failed: {exc}"[:200]
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="report only; no writes")
    mode.add_argument("--apply", action="store_true", help="snapshot legacy rows and migrate")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--file-id", type=int, default=None)
    args = parser.parse_args(argv)

    settings = get_settings()
    setup_logging(settings.logs_dir, "reentity")
    repo = FSIRepository(settings.db_path)
    if not object_embedding_available():
        log.warning("CLIP model not loaded: object entities will fail; run native/bin/fetch-vision-models.sh")

    if args.apply:
        _ensure_tables(repo)
        _snapshot_and_clear_legacy(repo)
    targets = _legacy_targets(repo, args.limit, args.file_id)
    if args.dry_run:
        # Dry-run reads the live rows (nothing was snapshotted or cleared).
        log.info("dry-run files=%s", len(targets))
    else:
        log.info("apply files=%s", len(targets))

    counts: dict[str, int] = {}
    started = time.monotonic()
    for idx, fid in enumerate(targets, 1):
        try:
            result = migrate_file(repo, settings, fid, apply=args.apply)
        except Exception as exc:
            result = {"file_id": fid, "status": "error", "detail": str(exc)[:200]}
            if args.apply:
                with repo.connect() as conn:
                    conn.execute(
                        f"INSERT OR REPLACE INTO {MIGRATION_TABLE}(file_id, status, detail, updated_at) VALUES (?,?,?,?)",
                        (fid, "error", result["detail"], utc_now()),
                    )
        counts[result["status"]] = counts.get(result["status"], 0) + 1
        if args.apply and result["status"] != "error":
            with repo.connect() as conn:
                conn.execute(
                    f"INSERT OR REPLACE INTO {MIGRATION_TABLE}(file_id, status, detail, updated_at) VALUES (?,?,?,?)",
                    (fid, result["status"], result.get("detail"), utc_now()),
                )
        if args.dry_run and idx <= 20:
            print(json.dumps(result, ensure_ascii=False))
        if idx % 100 == 0:
            log.info("progress %s/%s counts=%s secs=%.0f", idx, len(targets), counts, time.monotonic() - started)
    print(json.dumps({"files": len(targets), "counts": counts, "secs": round(time.monotonic() - started, 1)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
