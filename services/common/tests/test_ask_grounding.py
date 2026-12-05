"""Tests for Ask citation grounding post-check."""

from __future__ import annotations

from marvinos_common.ask_grounding import ask_citations, verify_ask_grounding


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
