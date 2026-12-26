"""Disk-space summary from statvfs, the file index, and the snapshot store."""

from __future__ import annotations

import os
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any

from marvinos_common.snapshots import capability, overview


def _statvfs(path: str) -> dict[str, int]:
    try:
        st = os.statvfs(path)
    except OSError:
        return {"total_bytes": 0, "free_bytes": 0, "used_bytes": 0}
    total = int(st.f_frsize * st.f_blocks)
    free = int(st.f_frsize * st.f_bavail)
    return {"total_bytes": total, "free_bytes": free, "used_bytes": max(0, total - free)}


def largest_indexed_directories(repo: Any, *, home_only: bool = False, limit: int = 25) -> list[dict[str, Any]]:
    """Sum indexed file sizes by parent directory. Does not walk the disk."""
    totals: dict[str, int] = defaultdict(int)
    counts: dict[str, int] = defaultdict(int)
    with repo.connect() as conn:
        rows = conn.execute(
            "SELECT path, size FROM files WHERE deleted = 0 AND parent_id IS NULL"
        )
        for row in rows:
            path = str(row["path"] or "")
            if home_only and not (path == "/home" or path.startswith("/home/")):
                continue
            parent = str(Path(path).parent) if path else ""
            if not parent:
                continue
            totals[parent] += int(row["size"] or 0)
            counts[parent] += 1
    ranked = sorted(totals.items(), key=lambda item: item[1], reverse=True)[: max(1, int(limit))]
    return [
        {"path": path, "bytes": size, "files": counts[path]}
        for path, size in ranked
    ]


def disk_space_summary(repo: Any | None = None, *, home_only: bool = False) -> dict[str, Any]:
    root = _statvfs("/")
    home = _statvfs("/home")
    snapshots: dict[str, Any]
    try:
        cap = capability()
        if cap.get("supported"):
            # overview() mounts the snapshot store before measuring it.
            space = (overview() or {}).get("space") or {}
            snapshots = {"supported": True, **space}
        else:
            snapshots = {
                "supported": False,
                "reason": cap.get("reason") or "Snapshots are not supported.",
                "used_bytes": 0,
                "cap_bytes": 0,
                "cap_percent": 25,
                "over_cap": False,
            }
    except Exception as exc:  # noqa: BLE001
        snapshots = {"supported": False, "reason": str(exc), "used_bytes": 0, "cap_bytes": 0}
    directories: list[dict[str, Any]] = []
    if repo is not None:
        try:
            directories = largest_indexed_directories(repo, home_only=home_only)
        except Exception as exc:  # noqa: BLE001
            directories = []
            snapshots = {**snapshots, "index_error": str(exc)}
    baobab = shutil.which("baobab")
    return {
        "root": root,
        "home": home,
        "home_only": bool(home_only),
        "free_bytes": root["free_bytes"],
        "directories": directories,
        "snapshots": snapshots,
        "baobab": baobab or "",
        "source": "index",
    }
