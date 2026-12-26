"""Move a file into the calling user's Trash."""

from __future__ import annotations

import os
import pwd
import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from marvinos_common.access import AccessPrincipal, home_dir_for_username, user_can_read_path


def principal_may_trash(path: str | Path, principal: AccessPrincipal | None) -> bool:
    """True when the caller can read the file and may remove it from its folder."""
    if principal is None:
        return False
    target = Path(path)
    if not user_can_read_path(target, principal):
        return False
    try:
        st = target.stat()
        parent = target.parent.stat()
    except OSError:
        return False
    if st.st_uid == principal.uid or parent.st_uid == principal.uid:
        return True
    if parent.st_gid in principal.gids and parent.st_mode & 0o020:
        return True
    return bool(parent.st_mode & 0o002)


def _trash_root_for(path: Path, home: Path, uid: int) -> Path:
    home_dev = home.stat().st_dev
    if path.stat().st_dev == home_dev:
        return home / ".local" / "share" / "Trash"
    top = path.parent
    while top != top.parent and top.stat().st_dev == path.stat().st_dev:
        parent = top.parent
        if parent.stat().st_dev != path.stat().st_dev:
            break
        top = parent
    shared = top / ".Trash" / str(uid)
    if shared.is_dir() or (top / ".Trash").is_dir():
        return shared
    return top / f".Trash-{uid}"


def _unique_trash_name(files_dir: Path, filename: str) -> str:
    candidate = filename or "file"
    if not (files_dir / candidate).exists() and not (files_dir.parent / "info" / f"{candidate}.trashinfo").exists():
        return candidate
    stem = Path(candidate).stem
    suffix = Path(candidate).suffix
    index = 1
    while True:
        name = f"{stem}.{index}{suffix}"
        if not (files_dir / name).exists() and not (files_dir.parent / "info" / f"{name}.trashinfo").exists():
            return name
        index += 1


def trash_path(path: str | Path, principal: AccessPrincipal) -> str:
    """Move ``path`` into the principal's Trash and return the trash file path."""
    source = Path(path)
    if not source.is_file():
        raise FileNotFoundError(str(source))
    if not principal_may_trash(source, principal):
        raise PermissionError(f"Cannot trash {source}")
    home = Path(home_dir_for_username(principal.username))
    trash_root = _trash_root_for(source, home, principal.uid)
    files_dir = trash_root / "files"
    info_dir = trash_root / "info"
    files_dir.mkdir(parents=True, exist_ok=True)
    info_dir.mkdir(parents=True, exist_ok=True)
    name = _unique_trash_name(files_dir, source.name)
    dest = files_dir / name
    info = info_dir / f"{name}.trashinfo"
    original = str(source)
    stamp = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    info.write_text(
        "[Trash Info]\n"
        f"Path={quote(original, safe='/')}\n"
        f"DeletionDate={stamp}\n",
        encoding="utf-8",
    )
    try:
        os.rename(source, dest)
    except OSError:
        try:
            shutil.move(str(source), str(dest))
        except Exception:
            info.unlink(missing_ok=True)
            raise
    try:
        gid = pwd.getpwuid(principal.uid).pw_gid
        os.chown(dest, principal.uid, gid)
        os.chown(info, principal.uid, gid)
        os.chown(files_dir, principal.uid, gid)
        os.chown(info_dir, principal.uid, gid)
        os.chown(trash_root, principal.uid, gid)
    except OSError:
        pass
    return str(dest)
