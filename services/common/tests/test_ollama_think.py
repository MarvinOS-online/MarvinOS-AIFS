"""Text chat and generate disable thinking and keep a visible answer."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common.ollama_client import OllamaClient  # noqa: E402
from marvinos_common import token_engine  # noqa: E402


class _Resp:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def _client() -> OllamaClient:
    return OllamaClient("http://127.0.0.1:11434", timeout=5.0)


def test_generate_sends_think_false_and_falls_back_to_thinking() -> None:
    client = _client()
    captured: dict = {}

    def _request(method, path, **kwargs):
        captured["method"] = method
        captured["path"] = path
        captured["json"] = kwargs.get("json")
        return _Resp({"response": "", "thinking": "I saw the dog."})

    with mock.patch.object(client, "_request", side_effect=_request), mock.patch.object(
        client, "_raise_for_status"
    ):
        text = client.generate("qwen3.5:9b", "correct this")

    assert captured["path"] == "/api/generate"
    assert captured["json"]["think"] is False
    assert text == "I saw the dog."


def test_chat_sends_think_false_and_fills_empty_content() -> None:
    client = _client()
    captured: dict = {}

    def _request(method, path, **kwargs):
        captured["path"] = path
        captured["json"] = kwargs.get("json")
        return _Resp(
            {
                "model": "qwen3.5:9b",
                "message": {"role": "assistant", "content": "", "thinking": "I saw the dog."},
            }
        )

    with mock.patch.object(client, "_request", side_effect=_request), mock.patch.object(
        client, "_raise_for_status"
    ):
        body = client.chat("qwen3.5:9b", [{"role": "user", "content": "i seen the dog"}])

    assert captured["path"] == "/api/chat"
    assert captured["json"]["think"] is False
    assert body["message"]["content"] == "I saw the dog."


def test_scheduled_chat_uses_thinking_when_content_is_empty(monkeypatch) -> None:
    class _Engine:
        def chat(self, url, model, messages, **kwargs):
            return {
                "model": model,
                "message": {"role": "assistant", "content": "", "thinking": "hello"},
            }

    monkeypatch.setattr(token_engine, "get_engine", lambda: _Engine())
    monkeypatch.setattr(token_engine, "default_model", lambda role: "qwen3.5:9b")
    monkeypatch.setattr(
        token_engine, "ranked_engine_urls", lambda role, want_model=None: ["http://gpu"]
    )
    body = token_engine.scheduled_chat([{"role": "user", "content": "hi"}])
    assert body["message"]["content"] == "hello"
