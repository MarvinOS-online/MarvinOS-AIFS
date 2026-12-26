"""Path exclusions for files and folders."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from marvinos_common.exclusion_store import (
    covering_exclusion,
    load_exclusion_paths,
    path_is_excluded,
    rag_membership,
    save_exclusion_paths,
    set_paths_excluded,
)


def test_file_and_folder_prefix_match(tmp_path: Path):
    store = tmp_path / "exclusions.json"
    folder = str(tmp_path / "skip-me")
    note = str(tmp_path / "note.txt")
    save_exclusion_paths(store, [folder, note])
    paths = load_exclusion_paths(store)
    assert path_is_excluded(note, paths)
    assert path_is_excluded(folder + "/child.txt", paths)
    assert not path_is_excluded(str(tmp_path / "keep.txt"), paths)
    assert covering_exclusion(folder + "/child.txt", paths) == folder


def test_exclude_and_include_round_trip(tmp_path: Path):
    store = tmp_path / "exclusions.json"
    note = str(tmp_path / "note.txt")
    excluded = set_paths_excluded(store, [note], excluded=True)
    assert excluded["changed"] == [note]
    assert path_is_excluded(note, load_exclusion_paths(store))
    included = set_paths_excluded(store, [note], excluded=False)
    assert included["changed"] == [note]
    assert not path_is_excluded(note, load_exclusion_paths(store))
    data = json.loads(store.read_text(encoding="utf-8"))
    assert ".git" in data["exclude"]


def test_include_blocked_by_parent_folder(tmp_path: Path):
    store = tmp_path / "exclusions.json"
    folder = str(tmp_path / "private")
    note = folder + "/secret.txt"
    set_paths_excluded(store, [folder], excluded=True)
    with pytest.raises(ValueError, match="still excluded"):
        set_paths_excluded(store, [note], excluded=False)


def test_include_file_still_covered_after_removing_exact_path(tmp_path: Path):
    store = tmp_path / "exclusions.json"
    folder = str(tmp_path / "private")
    note = folder + "/secret.txt"
    set_paths_excluded(store, [note, folder], excluded=True)
    result = set_paths_excluded(store, [note], excluded=False)
    assert note not in result["paths"]
    assert folder in result["paths"]
    assert result["blocked"] == [{"path": note, "covered_by": folder}]


def test_rag_membership_included_and_excluded(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    note = home / "note.txt"
    note.write_text("hello", encoding="utf-8")
    hidden = home / ".cache" / "note.txt"
    hidden.parent.mkdir()
    hidden.write_text("hello", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("hello", encoding="utf-8")
    kwargs = {
        "scan_roots": [str(home)],
        "name_exclusions": {".git", ".cache"},
        "exclude_hidden": True,
        "path_prefixes": [],
    }
    assert rag_membership(str(note), **kwargs)["included"] is True
    assert rag_membership(str(hidden), **kwargs)["excluded"] is True
    assert rag_membership(str(outside), **kwargs)["included"] is False
    kwargs["path_prefixes"] = [str(note)]
    assert rag_membership(str(note), **kwargs)["excluded"] is True
