"""Engine-neutral scheduler: ranking, failover, and response shaping."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common.ollama_client import PeerRateLimited  # noqa: E402
from marvinos_common import token_engine  # noqa: E402


class _FakeEngine:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def chat(self, url, model, messages, **kwargs):
        self.calls.append(url)
        if url.endswith("bad"):
            raise RuntimeError("down")
        return {"model": model, "message": {"role": "assistant", "content": "hello"}}

    def generate(self, url, model, prompt, **kwargs):
        self.calls.append(url)
        return "generated"

    def embed(self, url, model, text, **kwargs):
        self.calls.append(url)
        return [0.1, 0.2]

    def vision(self, url, model, prompt, images, **kwargs):
        self.calls.append(url)
        return "a cat"

    def health(self, role):
        return {"ok": True, "role": role, "model": "m", "engine": "fake"}


def test_default_engine_is_ollama(monkeypatch):
    monkeypatch.delenv("MARVINOS_TOKEN_ENGINE", raising=False)
    assert token_engine.engine_name() == "ollama"
    assert isinstance(token_engine.get_engine(), token_engine.OllamaEngine)


def test_unknown_engine_is_rejected(monkeypatch):
    monkeypatch.setenv("MARVINOS_TOKEN_ENGINE", "other")
    with pytest.raises(token_engine.EngineError) as exc:
        token_engine.get_engine()
    assert exc.value.status == 503


def test_chat_fails_over_and_shapes_response(monkeypatch):
    fake = _FakeEngine()
    monkeypatch.setattr(token_engine, "get_engine", lambda: fake)
    monkeypatch.setattr(token_engine, "default_model", lambda role: "qwen")
    monkeypatch.setattr(
        token_engine,
        "ranked_engine_urls",
        lambda role, want_model=None: ["http://bad", "http://good"],
    )
    body = token_engine.scheduled_chat([{"role": "user", "content": "hi"}])
    assert fake.calls == ["http://bad", "http://good"]
    assert body["message"]["content"] == "hello"
    assert body["done"] is True


def test_rate_limit_maps_to_429(monkeypatch):
    class _Limited(_FakeEngine):
        def chat(self, url, model, messages, **kwargs):
            raise PeerRateLimited("busy")

    monkeypatch.setattr(token_engine, "get_engine", lambda: _Limited())
    monkeypatch.setattr(token_engine, "default_model", lambda role: "qwen")
    monkeypatch.setattr(
        token_engine, "ranked_engine_urls", lambda role, want_model=None: ["http://gpu"]
    )
    with pytest.raises(token_engine.EngineError) as exc:
        token_engine.scheduled_chat([{"role": "user", "content": "hi"}])
    assert exc.value.status == 429


def test_no_ranked_url_is_503(monkeypatch):
    monkeypatch.setattr(token_engine, "default_model", lambda role: "qwen")
    monkeypatch.setattr(token_engine, "ranked_engine_urls", lambda role, want_model=None: [])
    with pytest.raises(token_engine.EngineError) as exc:
        token_engine.scheduled_generate("hi")
    assert exc.value.status == 503
