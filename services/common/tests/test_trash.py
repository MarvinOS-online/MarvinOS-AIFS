"""Trash helper moves a file into the caller's Trash."""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common.access import AccessPrincipal  # noqa: E402
from marvinos_common import trash as trash_mod  # noqa: E402


def test_trash_path_moves_file_and_writes_info(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    photo = home / "face.jpg"
    photo.write_bytes(b"jpeg")
    principal = AccessPrincipal.from_os()
    monkeypatch.setattr(trash_mod, "home_dir_for_username", lambda _name: str(home))
    dest = Path(trash_mod.trash_path(photo, principal))
    assert not photo.exists()
    assert dest.is_file()
    info = dest.parent.parent / "info" / f"{dest.name}.trashinfo"
    text = info.read_text(encoding="utf-8")
    assert "Path=" in text
    assert str(photo) in text or str(photo).replace("/", "%2F") in text
    assert dest.read_bytes() == b"jpeg"
    assert os.stat(dest).st_uid == principal.uid
