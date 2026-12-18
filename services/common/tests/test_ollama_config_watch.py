"""Config watcher should fire only after GPU/endpoint files settle."""

from __future__ import annotations

import time
from pathlib import Path

from marvinos_common.ollama_config_watch import (
    OllamaConfigWatcher,
    ollama_config_fingerprint,
)


def test_fingerprint_tracks_mtime_and_missing(tmp_path: Path):
    fp0 = ollama_config_fingerprint(tmp_path)
    assert all(row[1] == 0 and row[2] == 0 for row in fp0)

    path = tmp_path / "ollama_endpoints.json"
    path.write_text('{"local":{"vision":true}}\n', encoding="utf-8")
    fp1 = ollama_config_fingerprint(tmp_path)
    assert fp1 != fp0
    names = {row[0] for row in fp1}
    assert "ollama_gpus.json" in names
    assert "ollama_endpoints.json" in names


def test_watcher_settles_before_ready(tmp_path: Path):
    watch = OllamaConfigWatcher(tmp_path, settle_seconds=0.2)
    assert watch.poll_ready() is False

    (tmp_path / "ollama_gpus.json").write_text('{"gpus":[]}\n', encoding="utf-8")
    assert watch.poll_ready() is False
    time.sleep(0.25)
    assert watch.poll_ready() is True
    assert watch.poll_ready() is False
