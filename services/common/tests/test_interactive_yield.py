"""Interactive Search/Ask yield must hold indexers without touching manual pause."""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

from marvinos_common.db import (
    INTERACTIVE_YIELD_GRACE_SEC,
    FSIRepository,
)

_FILE_API = Path(__file__).resolve().parents[2] / "file_api"
if str(_FILE_API) not in sys.path:
    sys.path.insert(0, str(_FILE_API))


def test_begin_end_refcount_and_grace(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MARVINOS_GPU_SESSION_PATH", str(tmp_path / "gpu-session.json"))
    repo = FSIRepository(tmp_path / "fsi.db")
    assert not repo.indexing_yielded()
    assert not repo.indexing_held()

    repo.begin_interactive_yield()
    repo.begin_interactive_yield()
    assert repo._yield_holders == 2
    assert repo.indexing_yielded()
    assert repo.indexing_held()

    repo.end_interactive_yield()
    assert repo._yield_holders == 1
    until_held = float(repo.get_state("indexing_yield_until") or 0)
    assert until_held > time.time() + 10

    repo.end_interactive_yield()
    assert repo._yield_holders == 0
    until_grace = float(repo.get_state("indexing_yield_until") or 0)
    remaining = until_grace - time.time()
    assert 0 < remaining <= INTERACTIVE_YIELD_GRACE_SEC + 0.5
    assert repo.indexing_yielded()
    time.sleep(INTERACTIVE_YIELD_GRACE_SEC + 0.2)
    assert not repo.indexing_yielded()
    assert not repo.indexing_held()


def test_lease_expiry_after_simulated_crash(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MARVINOS_GPU_SESSION_PATH", str(tmp_path / "gpu-session.json"))
    repo = FSIRepository(tmp_path / "fsi.db")
    repo.begin_interactive_yield()
    assert repo.indexing_yielded()

    # File API died: in-process holders vanish and the leftover lease expires.
    repo._yield_holders = 0
    repo._yield_refresh_stop.set()
    crashed = FSIRepository(tmp_path / "fsi.db")
    crashed.set_state("indexing_yield_until", f"{time.time() - 0.1:.3f}")
    assert not crashed.indexing_yielded()
    assert not crashed.indexing_held()


def test_indexing_held_for_pause_or_yield(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MARVINOS_GPU_SESSION_PATH", str(tmp_path / "gpu-session.json"))
    repo = FSIRepository(tmp_path / "fsi.db")
    repo.set_indexing_paused(True)
    assert repo.indexing_paused()
    assert repo.indexing_held()
    repo.set_indexing_paused(False)

    repo.begin_interactive_yield()
    assert not repo.indexing_paused()
    assert repo.indexing_yielded()
    assert repo.indexing_held()
    repo.end_interactive_yield()


def test_end_yield_does_not_clear_manual_pause(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MARVINOS_GPU_SESSION_PATH", str(tmp_path / "gpu-session.json"))
    repo = FSIRepository(tmp_path / "fsi.db")
    repo.set_indexing_paused(True)
    repo.begin_interactive_yield()
    repo.end_interactive_yield()
    assert repo.indexing_paused()
    assert repo.indexing_held()
    stats = repo.stats()
    assert stats["indexing_paused"] is True
    assert stats["indexing_held"] is True


class FileApiYieldHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("MARVINOS_ENFORCE_USER_ACCESS", "true")
        os.environ.setdefault("INDEXER_DATA_DIR", "/tmp/marvinos-test-indexer")
        os.environ.setdefault("INDEXER_CONFIG_DIR", "/tmp/marvinos-test-indexer/config")
        os.environ.setdefault("INDEXER_LOGS_DIR", "/tmp/marvinos-test-indexer/logs")
        os.environ.setdefault("PROMPTS_DIR", "/tmp/marvinos-test-indexer/prompts")
        os.environ.setdefault("FSI_DB_PATH", "/tmp/marvinos-test-indexer/fsi.db")
        Path(os.environ["INDEXER_CONFIG_DIR"]).mkdir(parents=True, exist_ok=True)
        Path(os.environ["INDEXER_LOGS_DIR"]).mkdir(parents=True, exist_ok=True)
        Path(os.environ["PROMPTS_DIR"]).mkdir(parents=True, exist_ok=True)

    def test_search_needs_gpu_only_for_rag_and_both(self) -> None:
        import main as file_api

        self.assertFalse(file_api._search_needs_gpu("filesystem"))
        self.assertTrue(file_api._search_needs_gpu("rag"))
        self.assertTrue(file_api._search_needs_gpu("both"))
        self.assertFalse(file_api._search_needs_gpu(""))
