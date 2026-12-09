"""Sticky Ask context must not cover a new topical facet (forces re-RAG)."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

_COMMON = Path(__file__).resolve().parents[1]
_FILE_API = Path(__file__).resolve().parents[2] / "file_api"
for p in (_COMMON, _FILE_API):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


class AskContextCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("MARVINOS_ENFORCE_USER_ACCESS", "true")
        os.environ.setdefault("INDEXER_DATA_DIR", "/tmp/marvinos-test-indexer")
        os.environ.setdefault("INDEXER_CONFIG_DIR", "/tmp/marvinos-test-indexer/config")
        os.environ.setdefault("INDEXER_LOGS_DIR", "/tmp/marvinos-test-indexer/logs")
        os.environ.setdefault("PROMPTS_DIR", "/tmp/marvinos-test-indexer/prompts")
        os.environ.setdefault("FSI_DB_PATH", "/tmp/marvinos-test-indexer/fsi.db")
        Path(os.environ["INDEXER_CONFIG_DIR"]).mkdir(parents=True, exist_ok=True)
        Path(os.environ["INDEXER_LOGS_DIR"]).mkdir(parents=True, exist_ok=True)
        Path(os.environ["PROMPTS_DIR"]).mkdir(parents=True, exist_ok=True)

    def test_bio_does_not_cover_ethics_followup(self) -> None:
        import main as file_api

        bio = (
            "### Source: john_vincent_resume.pdf\n"
            "John C. Vincent is a systems engineer in Austin.\n"
            "He worked at Acme Corp on storage and networking.\n"
        )
        self.assertTrue(
            file_api._context_covers_question(bio, "Who is John Vincent?")
        )
        self.assertFalse(
            file_api._context_covers_question(
                bio, "What does John Vincent believe in? What are his ethics?"
            )
        )

    def test_ethics_in_context_allows_sticky(self) -> None:
        import main as file_api

        ctx = (
            "John Vincent's ethics emphasize honesty and stewardship.\n"
            "His beliefs include open collaboration.\n"
        )
        self.assertTrue(
            file_api._context_covers_question(
                ctx, "What does John Vincent believe? His ethics?"
            )
        )

    def test_pronoun_tell_more_keeps_context(self) -> None:
        import main as file_api

        bio = "John Vincent built distributed systems at Acme."
        self.assertTrue(file_api._context_covers_question(bio, "Tell me more about him"))

    def test_foreign_resume_demoted_when_subject_resume_exists(self) -> None:
        """Friend's resume mentioning an internship must not beat the subject's own CV."""
        import main as file_api

        query = "tell me about John Vincent"
        own = file_api.SearchHit(
            path="/home/john/Archive/John.C.Vincent.resume.odt",
            filename="John.C.Vincent.resume.odt",
            content_type="document",
            fact_card="- subjects: [John Vincent] | kind: fact | text: Principal DevOps Engineer",
            fts_score=-1.0,
            sources=["fsi"],
        )
        friend = file_api.SearchHit(
            path="/tmp/MikeHelmsResume.docx",
            filename="MikeHelmsResume.docx",
            content_type="document",
            summary="Forrest Helms, Philadelphia…",
            fact_card=(
                "- subjects: [John Vincent] | kind: fact | text: "
                "Photography Internship – John C. Vincent Photography "
                "Rancocas Valley Regional HS – Graduated 07/07"
            ),
            fts_score=-8.0,
            sources=["fsi"],
        )
        self.assertTrue(file_api._subject_named_resume(own, query))
        self.assertTrue(
            file_api._foreign_resume_for_subject(
                friend, query, have_subject_resume=True
            )
        )
        paths = file_api._both_mode_selected(
            [friend, own], query, per_channel=4, limit=8
        )
        self.assertIn(own.path, paths)
        self.assertNotIn(friend.path, paths)

    def test_bio_ask_drops_invoice_and_password_noise(self) -> None:
        import main as file_api

        query = "tell me about John Vincent"
        resume = file_api.SearchHit(
            path="/tmp/John.C.Vincent.resume.odt",
            filename="John.C.Vincent.resume.odt",
            content_type="document",
            fact_card="- subjects: [John Vincent] | kind: role | text: Principal DevOps (03/2019–Present)",
            modified_time="2025-12-28T01:00:00+00:00",
            sources=["fsi"],
        )
        invoice = file_api.SearchHit(
            path="/tmp/1Password-invoice-2023-11-20.pdf",
            filename="1Password-invoice-2023-11-20.pdf",
            content_type="document",
            fact_card="- subjects: [John Vincent] | kind: fact | text: paid $21.55",
            modified_time="2023-11-20T00:00:00+00:00",
            sources=["fsi"],
        )
        password = file_api.SearchHit(
            path="/tmp/Password List.odt",
            filename="Password List.odt",
            content_type="document",
            fact_card="- subjects: [John Vincent] | kind: fact | text: verizon password",
            modified_time="2024-05-16T00:00:00+00:00",
            sources=["fsi"],
        )
        paths = file_api._both_mode_selected(
            [invoice, password, resume], query, per_channel=4, limit=8
        )
        self.assertEqual(paths, [resume.path])

    def test_entity_tokens_drop_professional_and_health_facets(self) -> None:
        import main as file_api

        self.assertEqual(
            file_api._entity_tokens("tell me about John's professional experience"),
            ["john"],
        )
        self.assertEqual(
            file_api._entity_tokens("about John Vincent's health"),
            ["john", "vincent"],
        )
        self.assertTrue(file_api._career_topic_query("John's professional experience"))
        self.assertEqual(
            file_api._ask_doc_class(
                file_api.SearchHit(
                    path="/tmp/1095a-2023.pdf",
                    filename="1095a-2023.pdf",
                    content_type="document",
                )
            ),
            "insurance",
        )
        self.assertFalse(
            file_api._topic_allows_doc_class(
                "about John Vincent's health", "insurance"
            )
        )
        self.assertTrue(
            file_api._topic_allows_doc_class(
                "about John Vincent's health", "clinical"
            )
        )

    def test_career_ask_prefers_resume_over_code(self) -> None:
        import main as file_api

        query = "tell me about John's professional experience"
        resume = file_api.SearchHit(
            path="/home/john/Documents/resume-wipro.docx",
            filename="resume-wipro.docx",
            content_type="document",
            summary="John C. Vincent is a Principal DevOps Engineer.",
            fact_card="[[section:identity]]\nsubjects: john c. vincent\n",
            modified_time="2026-08-12T14:53:00+00:00",
            sources=["fsi"],
        )
        code = file_api.SearchHit(
            path="/tmp/custom-page/index.tsx",
            filename="index.tsx",
            content_type="text",
            summary="export default function John()",
            sources=["fsi"],
        )
        paths = file_api._both_mode_selected(
            [code, resume], query, per_channel=4, limit=4
        )
        self.assertIn(resume.path, paths)
        self.assertNotIn(code.path, paths)

    def test_generic_named_own_resume_kept_beside_subject_named(self) -> None:
        """resume-wipro.docx is still John's CV even when John.C.Vincent.resume exists."""
        import main as file_api

        query = "tell me about John Vincent"
        named = file_api.SearchHit(
            path="/home/john/Archive/John.C.Vincent.resume.odt",
            filename="John.C.Vincent.resume.odt",
            content_type="document",
            fact_card="- subjects: [John Vincent] | kind: fact | text: Principal DevOps Engineer",
            summary="John C. Vincent is a Principal DevOps Engineer.",
            modified_time="2025-12-28T01:00:00+00:00",
            sources=["fsi"],
        )
        generic = file_api.SearchHit(
            path="/home/john/Documents/resume-wipro.docx",
            filename="resume-wipro.docx",
            content_type="document",
            fact_card=(
                "[[section:identity]]\nsubjects: john c. vincent, wipro\n"
                "filename: resume-wipro.docx\n"
            ),
            summary="John C. Vincent is a Principal DevOps Engineer with 20+ years of experience.",
            modified_time="2026-08-12T14:53:00+00:00",
            sources=["fsi"],
        )
        friend = file_api.SearchHit(
            path="/tmp/MikeHelmsResume.docx",
            filename="MikeHelmsResume.docx",
            content_type="document",
            fact_card=(
                "- subjects: [John Vincent] | kind: fact | text: "
                "Photography Internship – John C. Vincent Photography"
            ),
            summary="Forrest Helms, Philadelphia…",
            sources=["fsi"],
        )
        self.assertFalse(
            file_api._foreign_resume_for_subject(
                generic, query, have_subject_resume=True
            )
        )
        self.assertTrue(
            file_api._foreign_resume_for_subject(
                friend, query, have_subject_resume=True
            )
        )
        paths = file_api._both_mode_selected(
            [friend, generic, named], query, per_channel=4, limit=8
        )
        # Freshest own resume wins; stale named copies may be capped out.
        self.assertIn(generic.path, paths)
        self.assertNotIn(friend.path, paths)
        self.assertEqual(paths[0], generic.path)

    def test_freshest_own_resume_beats_stale_named_resume(self) -> None:
        """Documents/resume-wipro (newer mtime) outranks Archive John.C.Vincent.resume."""
        import main as file_api

        query = "tell me about John Vincent"
        stale_named = file_api.SearchHit(
            path="/home/john/Archive/John.C.Vincent.resume.odt",
            filename="John.C.Vincent.resume.odt",
            content_type="document",
            summary="John C. Vincent is a Principal DevOps Engineer at Downtown DevOps.",
            fact_card="- subjects: [John Vincent] | kind: role | text: Downtown DevOps (03/2019–Present)",
            modified_time="2025-12-28T01:00:00+00:00",
            document_date="12.28.2025",
            sources=["fsi"],
        )
        fresh_generic = file_api.SearchHit(
            path="/home/john/Documents/resume-wipro.docx",
            filename="resume-wipro.docx",
            content_type="document",
            summary="John C. Vincent is a Principal DevOps Engineer with 20+ years of experience.",
            fact_card=(
                "[[section:identity]]\nsubjects: john c. vincent, wipro\n"
                "- subjects: [John Vincent] | kind: role | text: "
                "Wipro / Cisco (04/2026–Present)\n"
                "- subjects: [John Vincent] | kind: role | text: "
                "Downtown DevOps (03/2019–12/2025)\n"
            ),
            modified_time="2026-08-12T14:53:00+00:00",
            document_date="2019",
            sources=["fsi"],
        )
        paths = file_api._both_mode_selected(
            [stale_named, fresh_generic], query, per_channel=4, limit=4
        )
        self.assertEqual(paths[0], fresh_generic.path)

    def test_newer_resume_preferred_over_older(self) -> None:
        import main as file_api

        query = "tell me about John Vincent"
        older = file_api.SearchHit(
            path="/tmp/john_vincent_resume_old.pdf",
            filename="john_vincent_resume_old.pdf",
            content_type="document",
            fact_card="- subjects: [John Vincent] | kind: role | text: Sysadmin (2010–2014)",
            modified_time="2020-01-01T00:00:00+00:00",
            document_date="2020",
            sources=["fsi"],
        )
        newer = file_api.SearchHit(
            path="/tmp/John.C.Vincent.resume.12.28.2025.odt",
            filename="John.C.Vincent.resume.12.28.2025.odt",
            content_type="document",
            fact_card=(
                "- subjects: [John Vincent] | kind: role | text: "
                "Principal DevOps Engineer (03/2019–Present)"
            ),
            modified_time="2024-06-01T00:00:00+00:00",
            document_date="12.28.2025",
            sources=["fsi"],
        )
        paths = file_api._both_mode_selected(
            [older, newer], query, per_channel=4, limit=8
        )
        self.assertEqual(paths[0], newer.path)

    def test_current_job_ask_demotes_phone_bills(self) -> None:
        import main as file_api

        query = "Where does John Vincent currently work?"
        self.assertTrue(file_api._career_topic_query(query))
        resume = file_api.SearchHit(
            path="/home/john/Documents/resume-wipro.docx",
            filename="resume-wipro.docx",
            content_type="document",
            summary="John C. Vincent is a Principal DevOps Engineer at Wipro.",
            fact_card=(
                "[[section:identity]]\nsubjects: john c. vincent, wipro\n"
                "- subjects: [John Vincent] | kind: role | text: "
                "Wipro / Cisco (04/2026–Present)\n"
            ),
            modified_time="2026-08-12T14:53:00+00:00",
            sources=["fsi"],
        )
        bill = file_api.SearchHit(
            path="/tmp/VZBill_4_11_2024.pdf",
            filename="VZBill_4_11_2024.pdf",
            content_type="document",
            summary="Account holder John Vincent, Verizon Wireless bill.",
            fact_card=(
                "- subjects: [John Vincent] | kind: fact | text: Verizon account"
            ),
            modified_time="2024-04-11T00:00:00+00:00",
            sources=["fsi"],
        )
        self.assertEqual(file_api._ask_doc_class(bill), "invoice")
        self.assertFalse(
            file_api._topic_allows_doc_class(query, "invoice", bill)
        )
        paths = file_api._both_mode_selected(
            [bill, resume],
            query,
            prefer_doc_classes=["resume"],
            per_channel=4,
            limit=4,
        )
        self.assertIn(resume.path, paths)
        self.assertNotIn(bill.path, paths)
