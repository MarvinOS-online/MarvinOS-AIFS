"""Enormous Chat search hits should ask a follow-up instead of pruning."""

from __future__ import annotations

import sys
from pathlib import Path

_FILE_API_DIR = Path(__file__).resolve().parents[2] / "file_api"
if str(_FILE_API_DIR) not in sys.path:
    sys.path.insert(0, str(_FILE_API_DIR))

from search_narrow import (  # noqa: E402
    ENORMOUS_HIT_THRESHOLD,
    NARROW_SEARCH_FALLBACK,
    narrow_search_question,
    search_needs_narrowing,
)


def test_search_needs_narrowing_threshold():
    assert search_needs_narrowing({"match_count": ENORMOUS_HIT_THRESHOLD}) is True
    assert search_needs_narrowing({"match_count": ENORMOUS_HIT_THRESHOLD - 1}) is False
    assert search_needs_narrowing({"candidate_count": 80}) is True
    assert search_needs_narrowing(None) is False


def test_narrow_search_question_falls_back(monkeypatch):
    def _boom(*_args, **_kwargs):
        raise RuntimeError("no model")

    monkeypatch.setattr("marvinos_common.token_engine.scheduled_chat", _boom)
    text = narrow_search_question("tell me about invoices", [{"filename": "a.pdf"}], 80)
    assert text == NARROW_SEARCH_FALLBACK
    assert "narrow" in text.lower()
