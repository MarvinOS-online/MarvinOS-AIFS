"""Sidecar placement: indexed trees stay clean; copies outside get a sidecar."""

from __future__ import annotations

from pathlib import Path

from marvinos_common.sidecar import (
    companion_path_for_sidecar,
    drop_sidecar,
    path_is_index_supported,
    sidecar_path_for,
    write_sidecar,
)


def test_index_supported_only_inside_scan_roots(tmp_path):
    home = tmp_path / "home"
    outside = tmp_path / "media"
    home.mkdir()
    outside.mkdir()
    indexed = home / "note.txt"
    exported = outside / "note.txt"
    indexed.write_text("hello", encoding="utf-8")
    exported.write_text("hello", encoding="utf-8")
    kwargs = {"exclusions": {".git"}, "exclude_hidden": True, "path_prefixes": []}
    assert path_is_index_supported(indexed, [home], **kwargs) is True
    assert path_is_index_supported(exported, [home], **kwargs) is False
    excluded = home / ".cache" / "note.txt"
    excluded.parent.mkdir()
    excluded.write_text("hello", encoding="utf-8")
    assert path_is_index_supported(excluded, [home], **kwargs) is False


def test_sidecar_round_trip_and_drop(tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("hello", encoding="utf-8")
    written = write_sidecar(
        target,
        sha256="abc",
        model="embed",
        chunks=[{"chunk_index": 0, "text": "hello", "vector": [0.1, 0.2]}],
    )
    assert written == sidecar_path_for(target)
    assert companion_path_for_sidecar(written) == target
    assert drop_sidecar(target) is True
    assert not written.exists()
