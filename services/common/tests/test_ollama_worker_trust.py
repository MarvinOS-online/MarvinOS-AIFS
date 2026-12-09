"""Fail closed: never send work to untrusted LLMWorker remotes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from marvinos_common.ollama_client import OllamaClient


def test_refuses_11443_without_client_certs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    endpoints = tmp_path / "ollama_endpoints.json"
    endpoints.write_text(
        json.dumps(
            {
                "endpoints": [
                    {
                        "url": "https://192.168.5.31:11443",
                        "text": True,
                        "rag": True,
                        "vision": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    class _Settings:
        def ollama_endpoints_path(self) -> Path:
            return endpoints

    monkeypatch.setattr(
        "marvinos_common.config.get_settings",
        lambda: _Settings(),
    )
    monkeypatch.setattr(
        "marvinos_common.llmworker.client_cert_paths",
        lambda: None,
    )

    client = OllamaClient("https://192.168.5.31:11443", insecure=True)
    with pytest.raises(RuntimeError, match="client certs missing"):
        client._ensure_attestation()
    assert client.healthy() is False


def test_explicit_opt_out_skips_trust_gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    endpoints = tmp_path / "ollama_endpoints.json"
    endpoints.write_text(
        json.dumps(
            {
                "endpoints": [
                    {
                        "url": "https://192.168.5.31:11443",
                        "mtls": False,
                        "require_attestation": False,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    class _Settings:
        def ollama_endpoints_path(self) -> Path:
            return endpoints

    monkeypatch.setattr(
        "marvinos_common.config.get_settings",
        lambda: _Settings(),
    )
    # Would fail if trust gate still ran without certs.
    monkeypatch.setattr(
        "marvinos_common.llmworker.client_cert_paths",
        lambda: None,
    )
    client = OllamaClient("https://192.168.5.31:11443", insecure=True)
    client._ensure_attestation()  # must not raise


def test_mtls_only_still_requires_certs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    endpoints = tmp_path / "ollama_endpoints.json"
    endpoints.write_text(
        json.dumps(
            {
                "endpoints": [
                    {
                        "url": "https://lab.example:11443",
                        "mtls": True,
                        "require_attestation": False,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    class _Settings:
        def ollama_endpoints_path(self) -> Path:
            return endpoints

    monkeypatch.setattr(
        "marvinos_common.config.get_settings",
        lambda: _Settings(),
    )
    monkeypatch.setattr(
        "marvinos_common.llmworker.client_cert_paths",
        lambda: None,
    )
    client = OllamaClient("https://lab.example:11443", insecure=True)
    with pytest.raises(RuntimeError, match="client certs missing"):
        client._ensure_attestation()
