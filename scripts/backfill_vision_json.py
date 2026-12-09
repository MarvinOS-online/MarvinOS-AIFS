#!/usr/bin/env python3
"""Temporary standalone backfill worker for cleaning existing vision outputs.

Walks rows in SQLite `files` that already have vision output
(`image_description`, `tags`, `fact_card`, or `visual_entities`), passes that
existing free-text output through a text LLM (e.g. qwen2.5) to extract clean
structured JSON (`caption`, `tags`, `objects`) without echoed-request
commentary or filler, writes the cleaned data back to `files`, and tracks
resume-safe progress in a separate `vision_json_backfill` table.

Does not re-run the vision model on images and does not modify the main
`vision_indexer` or `context_builder` services.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB = os.environ.get("FSI_DB_PATH", "/var/lib/marvinos/indexer/fsi.db")
DEFAULT_OLLAMA_URL = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
DEFAULT_MODEL = (
    os.environ.get("ANSWER_MODEL")
    or os.environ.get("SUMMARY_MODEL")
    or "qwen2.5:7b"
)
DEFAULT_VERSION = "json-backfill-v1"

SYSTEM_PROMPT = """You are a strict data-cleaning extractor.
You will be given existing noisy vision-model output for an image file (free-text description, tags, fact card, and any detected object labels/bboxes).
Extract ONLY the factual visual information into valid JSON with this exact schema:
{
  "caption": "1-3 concise factual sentences describing what is in the image.",
  "tags": ["lowercase", "concise", "tags"],
  "objects": [{"label": "object name", "bbox": [x, y, w, h]}]
}

Rules:
- Discard ALL assistant commentary, filler, meta-talk, chain-of-thought, or echoed user instructions (e.g., "Sure, here is...", "The user asked...", "Based on the image provided...").
- Keep `caption` factual and concise (empty string if no real visual facts exist).
- Keep `tags` lowercase, deduplicated, max 24 items; omit junk/filler words or internal IDs like person_xxxx / object_xxxx.
- In `objects`, preserve `bbox` as [x, y, w, h] if present in the input, or `null` if unknown. Omit empty/generic junk.
- Return ONLY raw JSON matching the schema. No markdown fences, no extra text."""

_STOP = False


def _handle_signal(signum: int, _frame: Any) -> None:
    global _STOP
    _STOP = True
    print(f"\n[backfill] signal {signum} received; stopping after current row...", flush=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def ensure_schema(conn: sqlite3.Connection) -> None:
    cols = {
        row[1]
        for row in conn.execute("PRAGMA table_info(files)").fetchall()
    }
    if "vision_prompt_version" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN vision_prompt_version TEXT")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS vision_json_backfill (
            file_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            raw_json TEXT,
            error TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_vision_json_backfill_status
        ON vision_json_backfill(status, prompt_version)
        """
    )
    conn.commit()


def call_ollama_json(
    ollama_url: str,
    model: str,
    prompt: str,
    timeout: float = 120.0,
) -> dict[str, Any]:
    url = ollama_url.rstrip("/") + "/api/generate"
    payload = {
        "model": model,
        "system": SYSTEM_PROMPT,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "options": {
            "temperature": 0.0,
            "num_predict": 700,
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    raw = (body.get("response") or "").strip()
    if not raw:
        raise ValueError("empty response from ollama")
    # Strip accidental markdown fences if a model emits them despite format=json
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"expected JSON object, got {type(parsed).__name__}")
    return parsed


def normalize_output(data: dict[str, Any], prompt_version: str) -> dict[str, Any]:
    caption = str(data.get("caption") or "").strip()
    caption = re.sub(r"\s+", " ", caption)[:1200]

    raw_tags = data.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = [t.strip() for t in re.split(r"[,;\n]+", raw_tags)]
    tags: list[str] = []
    seen_tags: set[str] = set()
    for t in raw_tags:
        s = re.sub(r"\s+", " ", str(t or "")).strip().lower()
        if not s or len(s) > 48 or s in seen_tags:
            continue
        if s.startswith(("person_", "object_")):
            continue
        seen_tags.add(s)
        tags.append(s)
        if len(tags) >= 24:
            break

    raw_objs = data.get("objects") or []
    objects: list[dict[str, Any]] = []
    if isinstance(raw_objs, list):
        for item in raw_objs:
            if isinstance(item, str):
                label = item.strip()
                bbox = None
            elif isinstance(item, dict):
                label = str(item.get("label") or item.get("name") or "").strip()
                bbox = item.get("bbox")
                if not (
                    isinstance(bbox, list)
                    and len(bbox) == 4
                    and all(isinstance(v, (int, float)) for v in bbox)
                ):
                    bbox = None
            else:
                continue
            if not label:
                continue
            objects.append({"label": label[:120], "bbox": bbox})
            if len(objects) >= 32:
                break

    return {
        "vision_prompt_version": prompt_version,
        "caption": caption,
        "tags": tags,
        "objects": objects,
    }


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def fetch_candidate_rows(
    conn: sqlite3.Connection,
    prompt_version: str,
    retry_errors: bool,
    limit: int | None,
) -> list[sqlite3.Row]:
    # Progress table may not exist yet (e.g. first dry-run); read-only fallback.
    if not _table_exists(conn, "vision_json_backfill"):
        skip_clause = ""
        skip_params: list[Any] = []
    elif retry_errors:
        skip_clause = """
            AND NOT EXISTS (
                SELECT 1 FROM vision_json_backfill b
                WHERE b.file_id = f.id
                  AND b.prompt_version = ?
                  AND b.status = 'done'
            )
        """
        skip_params = [prompt_version]
    else:
        skip_clause = """
            AND NOT EXISTS (
                SELECT 1 FROM vision_json_backfill b
                WHERE b.file_id = f.id
                  AND b.prompt_version = ?
                  AND b.status IN ('done', 'error')
            )
        """
        skip_params = [prompt_version]

    sql = f"""
        SELECT f.id, f.filename, f.path, f.image_description, f.summary,
               f.tags, f.fact_card, f.vision_prompt_version
        FROM files f
        WHERE f.deleted = 0
          AND (
              (f.image_description IS NOT NULL AND f.image_description != '')
              OR (f.content_type = 'image' AND (
                  (f.tags IS NOT NULL AND f.tags != '')
                  OR (f.fact_card IS NOT NULL AND f.fact_card != '')
              ))
              OR EXISTS (SELECT 1 FROM visual_entities ve WHERE ve.file_id = f.id)
          )
          AND COALESCE(f.vision_prompt_version, '') != ?
          {skip_clause}
        ORDER BY f.id ASC
    """
    params: list[Any] = [prompt_version, *skip_params]
    if limit is not None and limit > 0:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def fetch_visual_entities(conn: sqlite3.Connection, file_id: int) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            "SELECT kind, label, bbox FROM visual_entities WHERE file_id = ?",
            (file_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    out: list[dict[str, Any]] = []
    for r in rows:
        bbox = None
        if r["bbox"]:
            try:
                bbox = json.loads(r["bbox"])
            except Exception:
                bbox = None
        out.append({"kind": r["kind"], "label": r["label"], "bbox": bbox})
    return out


def build_input_prompt(row: sqlite3.Row, entities: list[dict[str, Any]]) -> str:
    parts = [
        f"filename: {row['filename']}",
        f"existing_image_description:\n{(row['image_description'] or '').strip()}",
        f"existing_tags:\n{(row['tags'] or '').strip()}",
        f"existing_fact_card:\n{(row['fact_card'] or '').strip()[:3000]}",
    ]
    if entities:
        parts.append(f"existing_visual_entities:\n{json.dumps(entities)}")
    return "\n\n".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Backfill existing vision free-text outputs into clean structured JSON via a text LLM."
    )
    parser.add_argument("--db", default=DEFAULT_DB, help=f"SQLite DB path (default: {DEFAULT_DB})")
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help=f"Ollama base URL (default: {DEFAULT_OLLAMA_URL})")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Text LLM model name (default: {DEFAULT_MODEL})")
    parser.add_argument("--version", default=DEFAULT_VERSION, help=f"vision_prompt_version tag (default: {DEFAULT_VERSION})")
    parser.add_argument("--limit", type=int, default=0, help="Max rows to process in this run (0 = all)")
    parser.add_argument("--timeout", type=float, default=120.0, help="Ollama request timeout in seconds")
    parser.add_argument("--retry-errors", action="store_true", help="Retry rows previously marked error")
    parser.add_argument("--dry-run", action="store_true", help="Print extracted JSON without writing to DB")
    args = parser.parse_args()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"[backfill] DB not found: {db_path}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")

    if not args.dry_run:
        ensure_schema(conn)

    rows = fetch_candidate_rows(
        conn,
        prompt_version=args.version,
        retry_errors=args.retry_errors,
        limit=args.limit or None,
    )
    print(
        f"[backfill] db={db_path} model={args.model} version={args.version} "
        f"pending={len(rows)} dry_run={args.dry_run}",
        flush=True,
    )

    done = 0
    errors = 0
    for idx, row in enumerate(rows, start=1):
        if _STOP:
            break
        file_id = int(row["id"])
        t0 = time.monotonic()
        try:
            entities = fetch_visual_entities(conn, file_id)
            prompt = build_input_prompt(row, entities)
            raw_obj = call_ollama_json(
                args.ollama_url,
                args.model,
                prompt,
                timeout=args.timeout,
            )
            cleaned = normalize_output(raw_obj, args.version)
            cleaned_json = json.dumps(cleaned, ensure_ascii=False)

            if args.dry_run:
                print(f"[dry-run {idx}/{len(rows)}] id={file_id} {row['filename']} -> {cleaned_json}", flush=True)
            else:
                now = utc_now()
                with conn:
                    conn.execute(
                        """
                        UPDATE files
                        SET image_description = ?,
                            summary = ?,
                            tags = ?,
                            fact_card = ?,
                            vision_prompt_version = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            cleaned["caption"],
                            cleaned["caption"],
                            json.dumps(cleaned["tags"], ensure_ascii=False),
                            cleaned_json,
                            args.version,
                            now,
                            file_id,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO vision_json_backfill
                            (file_id, status, prompt_version, raw_json, error, updated_at)
                        VALUES (?, 'done', ?, ?, NULL, ?)
                        ON CONFLICT(file_id) DO UPDATE SET
                            status = 'done',
                            prompt_version = excluded.prompt_version,
                            raw_json = excluded.raw_json,
                            error = NULL,
                            updated_at = excluded.updated_at
                        """,
                        (file_id, args.version, cleaned_json, now),
                    )
                print(
                    f"[ok {idx}/{len(rows)}] id={file_id} ({time.monotonic() - t0:.1f}s) "
                    f"tags={len(cleaned['tags'])} objects={len(cleaned['objects'])} {row['filename']}",
                    flush=True,
                )
            done += 1
        except (urllib.error.URLError, json.JSONDecodeError, ValueError, Exception) as exc:
            errors += 1
            err_msg = str(exc)[:1000]
            print(f"[err {idx}/{len(rows)}] id={file_id} {row['filename']}: {err_msg}", file=sys.stderr, flush=True)
            if not args.dry_run:
                now = utc_now()
                with conn:
                    conn.execute(
                        """
                        INSERT INTO vision_json_backfill
                            (file_id, status, prompt_version, raw_json, error, updated_at)
                        VALUES (?, 'error', ?, NULL, ?, ?)
                        ON CONFLICT(file_id) DO UPDATE SET
                            status = 'error',
                            prompt_version = excluded.prompt_version,
                            error = excluded.error,
                            updated_at = excluded.updated_at
                        """,
                        (file_id, args.version, err_msg, now),
                    )

    conn.close()
    print(f"[backfill] finished done={done} errors={errors} stopped={_STOP}", flush=True)
    return 0 if errors == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
