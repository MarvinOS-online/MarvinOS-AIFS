"""Conversation-end classification parsing for Chat follow-up listen."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_HELPER = Path(__file__).resolve().parents[3] / "desktop" / "gnome" / "conversation_end.py"


def _load():
    spec = importlib.util.spec_from_file_location("marvinos_conversation_end", _HELPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_conversation_end_from_chat_payload():
    helper = _load()
    assert helper.parse_conversation_end({"message": {"content": '{"ended": true}'}}) is True
    assert helper.parse_conversation_end({"message": {"content": '{"ended": false}'}}) is False
    assert helper.parse_conversation_end({"message": {"content": "```json\n{\"ended\": true}\n```"}}) is True


def test_parse_conversation_end_keeps_open_when_unclear():
    helper = _load()
    assert helper.parse_conversation_end({"message": {"content": "maybe later"}}) is False
    assert helper.parse_conversation_end("") is False
    assert helper.parse_conversation_end({"message": {"content": "ended: false"}}) is False
    assert helper.parse_conversation_end({"ended": True}) is True
