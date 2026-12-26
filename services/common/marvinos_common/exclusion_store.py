"""Read and update absolute path exclusions used by indexing and RAG."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from marvinos_common.config import DEFAULT_EXCLUSIONS
from marvinos_common.util import (
    normalize_exclusion_prefix,
    path_matches_exclusion_prefix,
    should_exclude,
)

EXCLUSIONS_NAME = "exclusions.json"


def exclusions_file(config_dir: Path | str) -> Path:
    return Path(config_dir) / EXCLUSIONS_NAME


def normalize_exclusion_path(raw: str) -> str:
    """Return an absolute exclusion path, or raise ValueError."""
    value = (raw or "").strip()
    if not value:
        raise ValueError("Path is required")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"Exclusion path must be absolute: {raw}")
    text = normalize_exclusion_prefix(str(path))
    if not text or text == "/":
        raise ValueError("Refusing to exclude the filesystem root")
    if "\x00" in text:
        raise ValueError("Invalid exclusion path")
    return text


def clean_exclusion_paths(paths: list[str] | tuple[str, ...]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        try:
            value = normalize_exclusion_path(str(raw))
        except ValueError:
            text = str(raw).strip()
            if not text:
                continue
            if text != "/":
                text = text.rstrip("/")
            value = text
        if not value or value in seen:
            continue
        seen.add(value)
        cleaned.append(value)
    return cleaned


def load_exclusion_document(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(data, list):
        return {"exclude": data}
    return data if isinstance(data, dict) else {}


def load_exclusion_paths(path: Path) -> list[str]:
    data = load_exclusion_document(path)
    raw = data.get("paths") or []
    if not isinstance(raw, list):
        return []
    return clean_exclusion_paths([str(item) for item in raw])


def covering_exclusion(target: str, prefixes: list[str]) -> str | None:
    """Return the exclusion prefix that covers ``target``, if any."""
    normalized = normalize_exclusion_prefix(target)
    for pref in prefixes:
        if path_matches_exclusion_prefix(normalized, [pref]):
            return pref
    return None


def path_is_excluded(target: str, prefixes: list[str]) -> bool:
    return covering_exclusion(target, prefixes) is not None


def path_under_scan_roots(target: str, scan_roots: list[str]) -> bool:
    text = normalize_exclusion_prefix(target) or str(target)
    for root in scan_roots:
        pref = normalize_exclusion_prefix(str(root))
        if not pref:
            continue
        if pref == "/" or text == pref or text.startswith(pref + "/"):
            return True
    return False


def rag_membership(
    target: str,
    *,
    scan_roots: list[str],
    name_exclusions: set[str],
    exclude_hidden: bool,
    path_prefixes: list[str],
) -> dict[str, Any]:
    """Return whether a file or folder currently participates in indexing/RAG."""
    path = Path(target)
    under_scan = path_under_scan_roots(target, scan_roots)
    skipped = should_exclude(
        path,
        name_exclusions,
        exclude_hidden=exclude_hidden,
        path_prefixes=path_prefixes,
    )
    included = under_scan and not skipped
    return {
        "included": included,
        "excluded": not included,
        "under_scan_root": under_scan,
        "covered_by": covering_exclusion(target, path_prefixes),
    }


def save_exclusion_paths(path: Path, paths: list[str]) -> list[str]:
    """Write ``paths`` while preserving name-based exclude entries."""
    data = load_exclusion_document(path) if path.is_file() else {}
    cleaned = clean_exclusion_paths(paths)
    data["paths"] = cleaned
    if "exclude" not in data or not isinstance(data.get("exclude"), list):
        data["exclude"] = list(DEFAULT_EXCLUSIONS)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    try:
        path.chmod(0o660)
    except OSError:
        pass
    return cleaned


def set_paths_excluded(
    path: Path,
    targets: list[str],
    *,
    excluded: bool,
) -> dict[str, Any]:
    """Add or remove exact exclusion paths.

    Including a path that is still covered by a parent exclusion raises
    ValueError naming that parent.
    """
    current = load_exclusion_paths(path)
    changed: list[str] = []
    blocked: list[dict[str, str]] = []
    normalized_targets = [normalize_exclusion_path(item) for item in targets]
    if not normalized_targets:
        raise ValueError("At least one path is required")

    if excluded:
        for target in normalized_targets:
            if path_is_excluded(target, current):
                continue
            current.append(target)
            changed.append(target)
    else:
        current_set = set(current)
        for target in normalized_targets:
            if target in current_set:
                current = [item for item in current if item != target]
                current_set.discard(target)
                changed.append(target)
            cover = covering_exclusion(target, current)
            if cover:
                blocked.append({"path": target, "covered_by": cover})

    if blocked and not changed:
        details = "; ".join(
            f"{item['path']} is still excluded by {item['covered_by']}" for item in blocked
        )
        raise ValueError(details)

    saved = save_exclusion_paths(path, current)
    return {
        "paths": saved,
        "changed": changed,
        "blocked": blocked,
        "excluded": excluded,
    }
