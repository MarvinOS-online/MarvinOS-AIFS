"""Tests for Ask citation grounding post-check."""

from __future__ import annotations

from marvinos_common.ask_grounding import (
    ask_citations,
    collapse_repeated_answer,
    verify_ask_grounding,
)


def test_grounded_quote_passes():
    answer, ok = verify_ask_grounding(
        'John worked at "Acme Corp" in 2019.',
        "Resume\nJohn worked at Acme Corp in 2019.\n",
    )
    assert ok is True
    assert "Acme Corp" in answer


def test_ungrounded_quote_refused():
    answer, ok = verify_ask_grounding(
        'He invented "teleportation in 1999" according to the file.',
        "Resume\nJohn worked at Acme Corp.\n",
    )
    assert ok is False
    assert "could not verify" in answer.lower()


def test_empty_context_refused():
    answer, ok = verify_ask_grounding("Anything at all.", "(no source context found)")
    assert ok is False
    assert "grounded source context" in answer.lower()


def test_citations_from_paths():
    cites = ask_citations(["/home/a/Resume.pdf", "/home/a/Resume.pdf", "/tmp/notes.txt"])
    assert cites == [
        {"path": "/home/a/Resume.pdf", "filename": "Resume.pdf"},
        {"path": "/tmp/notes.txt", "filename": "notes.txt"},
    ]


def test_invented_filename_refused():
    answer, ok = verify_ask_grounding(
        "See classified_ops.docx for the secret plan.",
        "Source: /home/a/Resume.pdf\nJohn worked at Acme.\n",
        selected_paths=["/home/a/Resume.pdf"],
    )
    assert ok is False
    assert "filename" in answer.lower()


def test_real_basename_citation_passes():
    answer, ok = verify_ask_grounding(
        "According to Resume.pdf he worked at Acme.",
        "Source path: /home/a/Resume.pdf\nJohn worked at Acme.\n",
        selected_paths=["/home/a/Resume.pdf"],
    )
    assert ok is True
    assert "Resume.pdf" in answer


def test_backtick_invented_path_refused():
    answer, ok = verify_ask_grounding(
        "Details are in `/etc/passwd` and notes.",
        "Source: /home/a/notes.txt\nhello world\n",
        selected_paths=["/home/a/notes.txt"],
    )
    assert ok is False
    assert "filename" in answer.lower()


def test_paren_filename_from_selected_passes():
    answer, ok = verify_ask_grounding(
        "The timeline is clear (notes.txt).",
        "file notes.txt says hello\n",
        selected_paths=["/tmp/project/notes.txt"],
    )
    assert ok is True


def test_wildcard_and_multi_selected_citations_pass():
    ctx = (
        "### Source: resume-wipro.docx\nPath: /home/john/Documents/resume-wipro.docx\n"
        "### Source: SOW-22-hours.odt\nPath: /tmp/SOW-22-hours.odt\n"
    )
    answer, ok = verify_ask_grounding(
        "See `SOW-22-hours*.odt` and `resume-wipro.docx / SOW-22-hours*.odt`.",
        ctx,
        selected_paths=[
            "/home/john/Documents/resume-wipro.docx",
            "/tmp/SOW-22-hours.odt",
        ],
    )
    assert ok is True
    assert "resume-wipro" in answer


def test_quoted_selected_filename_with_comma_passes():
    answer, ok = verify_ask_grounding(
        'According to "resume-wipro.docx," he works at Wipro.',
        "### Source: resume-wipro.docx\nPath: /home/a/resume-wipro.docx\nWipro role\n",
        selected_paths=["/home/a/resume-wipro.docx"],
    )
    assert ok is True


def test_quoted_web_title_matches_despite_dropped_comma():
    answer, ok = verify_ask_grounding(
        'According to "Philadelphia PA Hourly Weather | AccuWeather", it is 46°F.',
        "Web source: Philadelphia, PA Hourly Weather | AccuWeather\n"
        "URL: https://www.accuweather.com/en/us/philadelphia/19102/hourly-weather-forecast/350540\n"
        "The current temperature is 46°F.\n",
        selected_paths=[
            "https://www.accuweather.com/en/us/philadelphia/19102/hourly-weather-forecast/350540"
        ],
    )
    assert ok is True
    assert "46°F" in answer


def test_apostrophe_prose_not_treated_as_quote():
    """ASCII apostrophes in possessives must not trigger quote grounding."""
    answer, ok = verify_ask_grounding(
        "John's current employer is Wipro based on the resume.",
        "### Source: resume-wipro.docx\nJohn C. Vincent works at Wipro.\n",
        selected_paths=["/home/a/resume-wipro.docx"],
    )
    assert ok is True
    assert "Wipro" in answer


def test_collapse_repeated_answer_drops_stutter():
    stutter = (
        "John is an engineer.\n"
        "- He has a history of dealing with financial issues, as evidenced by a note stating X.\n"
        "- He has a history of dealing with financial issues, as evidenced by a note stating X.\n"
        "- He has a history of dealing with financial issues, as evidenced by a note stating X.\n"
    )
    cleaned = collapse_repeated_answer(stutter)
    assert cleaned.count("history of dealing with financial") == 1
    assert "John is an engineer." in cleaned
