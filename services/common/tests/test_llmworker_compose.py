"""Lean LLMWorker compose: named volumes, no host binds, one-shot integrity."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "Docker Extras" / "LLMWorker" / "docker-compose.yml"


def test_compose_uses_named_volumes_not_binds():
    text = COMPOSE.read_text(encoding="utf-8")
    assert "ollama-models:" in text
    assert "llmworker-certs:" in text
    assert "llmworker-attestation:" in text
    assert "integrity-verify:" in text
    assert "service_completed_successfully" in text
    assert 'restart: "no"' in text
    # No host bind mounts for models/certs/scripts
    assert "source: ${OLLAMA_MODELS_HOST" not in text
    assert "./certs:" not in text
    assert "./scripts/" not in text
    assert "./nginx:" not in text
    assert "./integrity:" not in text
    assert "Dockerfile.nginx" in text
    assert "Dockerfile.integrity" in text


def test_dockerfiles_exist():
    base = ROOT / "Docker Extras" / "LLMWorker"
    assert (base / "Dockerfile.nginx").is_file()
    assert (base / "Dockerfile.integrity").is_file()
    assert (base / "Dockerfile.ollama").is_file()
    assert (base / "scripts" / "integrity-verify.sh").is_file()
