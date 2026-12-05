"""Tests for host-local secrets store + peer.env redaction."""

from __future__ import annotations

import os
from pathlib import Path

from marvinos_common import secrets_store


def test_write_and_read_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    path = secrets_store.write_secret("peer-primary.token", "abc123token")
    assert path.is_file()
    assert oct(path.stat().st_mode & 0o777) == "0o640"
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


def test_migrate_system_env_strips_inline_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    env_path = tmp_path / "system.env"
    env_path.write_text(
        "QDRANT_URI=http://127.0.0.1:6333\n"
        "QDRANT_API_KEY=qdrant-secret-value\n"
        "QDRANT__SERVICE__API_KEY=qdrant-secret-value\n"
        "MARVINOS_LOCAL_API_TOKEN=local-token-value\n"
        "OLLAMA_BASE_URL=http://127.0.0.1:11434\n",
        encoding="utf-8",
    )
    assert secrets_store.migrate_system_env_file(env_path) is True
    text = env_path.read_text(encoding="utf-8")
    assert "qdrant-secret-value" not in text
    assert "local-token-value" not in text
    assert "QDRANT_API_KEY=" not in text or "QDRANT_API_KEY_FILE=" in text
    assert "MARVINOS_LOCAL_API_TOKEN=" not in text or "MARVINOS_LOCAL_API_TOKEN_FILE=" in text
    assert "QDRANT_API_KEY_FILE=" in text
    assert secrets_store.read_secret("qdrant.api-key") == "qdrant-secret-value"


def test_resolve_qdrant_api_key_prefers_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    monkeypatch.delenv("QDRANT_API_KEY_FILE", raising=False)
    secrets_store.persist_qdrant_api_key("from-secret")
    assert secrets_store.resolve_qdrant_api_key(inline="") == "from-secret"
    file_path = tmp_path / "alt.key"
    file_path.write_text("from-file\n", encoding="utf-8")
    # Secret name wins over file when both exist (resolve_token order).
    assert (
        secrets_store.resolve_qdrant_api_key(inline="", key_file=file_path)
        == "from-secret"
    )


def test_settings_hydrates_qdrant_key_file(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    key_file = tmp_path / "qdrant.api-key"
    key_file.write_text("file-hydrated-key\n", encoding="utf-8")
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    monkeypatch.setenv("QDRANT_API_KEY_FILE", str(key_file))
    # Clear cached settings if any.
    from marvinos_common import config as cfg

    cfg.get_settings.cache_clear()
    settings = cfg.Settings()
    assert settings.qdrant_api_key == "file-hydrated-key"
    cfg.get_settings.cache_clear()
