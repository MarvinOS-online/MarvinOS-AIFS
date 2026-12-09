from __future__ import annotations

import unittest

from marvinos_common.ask_grounding import collapse_repeated_answer
from marvinos_common.yaml_doc import (
    fact_recency_key,
    freshness_stamp,
    latest_date_in_text,
    record_recency_key,
)


class _FakeRecord:
    def __init__(self, **kwargs):
        self.document_date = kwargs.get("document_date")
        self.modified_time = kwargs.get("modified_time")
        self.fact_card = kwargs.get("fact_card", "")
        self.summary = kwargs.get("summary", "")
        self.extracted_text = kwargs.get("extracted_text", "")


class FreshnessStampTests(unittest.TestCase):
    def test_latest_date_in_text_prefers_newest_year(self) -> None:
        text = "Hired 2010. Promoted 2016. Current role 03/2019–Present."
        stamp = latest_date_in_text(text)
        # "Present" must not become "today"; the concrete end of the range is 2019.
        self.assertTrue(stamp.startswith("2019"))

    def test_present_does_not_outrank_end_dated_role(self) -> None:
        still_present = latest_date_in_text(
            "Tamman Inc — Senior DevOps (09/2016–Present)"
        )
        ended = latest_date_in_text(
            "Tamman Inc — Senior DevOps (09/2016–04/2025)"
        )
        self.assertTrue(ended.startswith("2025"))
        self.assertLess(still_present, ended)

    def test_month_year_role_dates(self) -> None:
        stamp = latest_date_in_text(
            "Wipro at Cisco 04/2026 – Present\nDowntown DevOps 03/2019 – 12/2025"
        )
        self.assertTrue(stamp.startswith("2026-04"))

    def test_freshness_uses_max_of_mtime_and_content(self) -> None:
        stamp = freshness_stamp(
            None,
            "2018-01-01T00:00:00",
            "Document revised 12.28.2025 for John Vincent",
        )
        self.assertTrue(stamp.startswith("2025-12-28"))

    def test_freshness_mtime_wins_when_content_is_older(self) -> None:
        stamp = freshness_stamp(
            "2015",
            "2024-11-01T12:00:00",
            "Role ended in 2016",
        )
        self.assertTrue(stamp.startswith("2024-11-01"))

    def test_fact_recency_mtime_beats_stale_document_date(self) -> None:
        # resume-wipro.docx: Word document_date=2019, mtime=2026-08
        wipro = fact_recency_key("2019", "2026-08-12T14:53:00", "Wipro 04/2026")
        dated = fact_recency_key(
            "12.28.2025",
            "2025-12-29T01:17:52",
            "Downtown 03/2019 – Present",
        )
        self.assertGreater(wipro, dated)

    def test_record_recency_prefers_rewritten_wipro_over_dated_export(self) -> None:
        wipro = _FakeRecord(
            document_date="2019",
            modified_time="2026-08-12T14:53:00",
            fact_card="Wipro 04/2026 – Present\nDowntown 03/2019 – 12/2025",
        )
        dated = _FakeRecord(
            document_date="12.28.2025",
            modified_time="2025-12-29T01:17:52",
            fact_card="Downtown DevOps 03/2019 – Present",
        )
        self.assertGreater(record_recency_key(wipro), record_recency_key(dated))

    def test_collapse_repeated_answer_drops_stutter(self) -> None:
        stutter = (
            "John is an engineer.\n"
            "- He has a history of dealing with financial issues, as evidenced by a note stating X.\n"
            "- He has a history of dealing with financial issues, as evidenced by a note stating X.\n"
            "- He has a history of dealing with financial issues, as evidenced by a note stating X.\n"
        )
        cleaned = collapse_repeated_answer(stutter)
        self.assertEqual(cleaned.count("history of dealing with financial"), 1)
        self.assertIn("John is an engineer.", cleaned)


if __name__ == "__main__":
    unittest.main()
