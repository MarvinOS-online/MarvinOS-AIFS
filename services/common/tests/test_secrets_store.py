"""Tests for host-local secrets store + peer.env redaction."""

from __future__ import annotations

import os
from pathlib import Path

from marvinos_common import secrets_store


def test_write_and_read_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    path = secrets_store.write_secret("peer-primary.token", "abc123token")
    assert path.is_file()
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert secrets_store.read_secret("peer-primary.token") == "abc123token"


def test_write_peer_env_redacts_token(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    env_path = tmp_path / "peer.env"
    secrets_store.write_peer_env(
        env_path,
        header_lines=[
            "# test",
            "MARVINOS_PEER_ID=p1",
            "MARVINOS_PEER_URL=https://omen.marvinos.online:8443",
        ],
        token="super-secret-token",
        extra_lines=["QDRANT_URI=https://omen.marvinos.online:8443/peer/qdrant"],
    )
    text = env_path.read_text(encoding="utf-8")
    assert "super-secret-token" not in text
    assert "MARVINOS_PEER_TOKEN=" not in text or "MARVINOS_PEER_TOKEN_FILE=" in text
    assert "MARVINOS_PEER_TOKEN_FILE=" in text
    assert secrets_store.read_secret("peer-primary.token") == "super-secret-token"


def test_migrate_peer_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    env_path = tmp_path / "peer.env"
    env_path.write_text(
        "MARVINOS_PEER_URL=https://x:8443\n"
        "MARVINOS_PEER_TOKEN=legacy-tok\n"
        "QDRANT_API_KEY=legacy-tok\n",
        encoding="utf-8",
    )
    assert secrets_store.migrate_peer_env_file(env_path) is True
    text = env_path.read_text(encoding="utf-8")
    assert "legacy-tok" not in text
    assert "MARVINOS_PEER_TOKEN_FILE=" in text
    assert secrets_store.read_secret("peer-primary.token") == "legacy-tok"


def test_rotate_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    secrets_store.write_secret("peer-primary.token", "old")
    new = secrets_store.rotate_secret("peer-primary.token")
    assert new and new != "old"
    assert secrets_store.read_secret("peer-primary.token") == new
