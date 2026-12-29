"""Shared GPU session lease used by Chat wake and other local apps."""

from __future__ import annotations

import time
from pathlib import Path

from marvinos_common.db import FSIRepository
from marvinos_common import gpu_session


def test_acquire_blocks_other_owner_and_expires(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MARVINOS_GPU_SESSION_PATH", str(tmp_path / "gpu-session.json"))
    held = gpu_session.acquire(owner="chat", reason="wake", uid=1000, ttl_sec=15)
    assert held["lease_id"]
    assert gpu_session.active()
    assert gpu_session.blocks_current_request()

    token = gpu_session.bind_request_lease(held["lease_id"])
    try:
        assert gpu_session.current_request_allowed()
        assert not gpu_session.blocks_current_request()
    finally:
        gpu_session.reset_request_lease(token)

    try:
        gpu_session.acquire(owner="voice", reason="grammar", uid=1000, ttl_sec=15)
        raise AssertionError("second owner should not take the lease")
    except PermissionError:
        pass

    same = gpu_session.acquire(owner="chat", reason="wake", uid=1000, ttl_sec=15)
    assert same["lease_id"] == held["lease_id"]

    assert gpu_session.release(held["lease_id"])
    assert not gpu_session.active()


def test_expired_lease_is_inactive(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MARVINOS_GPU_SESSION_PATH", str(tmp_path / "gpu-session.json"))
    held = gpu_session.acquire(owner="chat", reason="wake", ttl_sec=15)
    path = tmp_path / "gpu-session.json"
    import json

    payload = {
        "lease_id": held["lease_id"],
        "owner": "chat",
        "reason": "wake",
        "expires_at": time.time() - 1,
    }
    path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    assert not gpu_session.active()
    assert gpu_session.current_request_allowed()


def test_gpu_session_holds_indexing(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MARVINOS_GPU_SESSION_PATH", str(tmp_path / "gpu-session.json"))
    repo = FSIRepository(tmp_path / "fsi.db")
    assert not repo.indexing_held()
    held = gpu_session.acquire(owner="chat", reason="wake", ttl_sec=15)
    assert repo.indexing_held()
    assert not repo.indexing_paused()
    gpu_session.release(held["lease_id"])
    assert not repo.indexing_held()
