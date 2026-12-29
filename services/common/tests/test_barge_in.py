"""Barge-in relevance and yes/no parsing for Chat speech interrupts."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_HELPER = Path(__file__).resolve().parents[3] / "desktop" / "gnome" / "barge_in.py"


def _load():
    spec = importlib.util.spec_from_file_location("marvinos_barge_in", _HELPER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_barge_relevance_from_chat_payload():
    helper = _load()
    assert helper.parse_barge_relevance({"message": {"content": '{"relevant": true}'}}) is True
    assert helper.parse_barge_relevance({"message": {"content": '{"relevant": false}'}}) is False
    assert helper.parse_barge_relevance({"message": {"content": "```json\n{\"relevant\": true}\n```"}}) is True


def test_parse_barge_relevance_stays_unclear():
    helper = _load()
    assert helper.parse_barge_relevance({"message": {"content": "maybe"}}) is None
    assert helper.parse_barge_relevance("") is None


def test_parse_barge_likelihood():
    helper = _load()
    assert helper.parse_barge_likelihood({"message": {"content": '{"likelihood": 0.72}'}}) == 0.72
    assert helper.parse_barge_likelihood({"message": {"content": '{"likelihood": 72}'}}) == 0.72
    assert helper.parse_barge_likelihood({"message": {"content": '{"relevant": true}'}}) == 1.0
    assert helper.parse_barge_likelihood({"message": {"content": "maybe"}}) is None


def test_looks_not_addressed():
    helper = _load()
    assert helper.looks_not_addressed("I wasn't speaking to you")
    assert helper.looks_not_addressed("Sorry, I wasn't talking to you.")
    assert helper.looks_not_addressed("I was talking to someone else")
    assert not helper.looks_not_addressed("that sounds cold to me")


def test_parse_yes_no():
    helper = _load()
    assert helper.parse_yes_no("Yes, I was talking to you.") == "yes"
    assert helper.parse_yes_no("No, I wasn't.") == "no"
    assert helper.parse_yes_no("Please continue.") == "yes"
    assert helper.parse_yes_no("Don't continue.") == "no"
    assert helper.parse_yes_no("the weather is nice") == ""
