"""Chat source list keeps relevant files and websites, and drops dismissed hits."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

_FILE_API = Path(__file__).resolve().parents[2] / "file_api"
if str(_FILE_API) not in sys.path:
    sys.path.insert(0, str(_FILE_API))

import chat_api  # noqa: E402


PEPTIDE_ANSWER = """Based on the provided sources:

### References:
1. ACSJonCBonus.pdf
   (This document does not contain specific information about peptides but mentions a person named Jon Cevera working on projects related to CRM, which is unrelated.)

2. Peptides: What they are, potential benefits, and safety concerns - Harvard Health
3. Peptides: Types, Uses, and Benefits – WebMD
4.肽类益处与安全性指南 | 科尔尼医生 (ColumbiaDoctors)

These sources collectively provide a basic understanding of peptides but do not offer detailed personal information about any specific individual related to the topic.
"""

PDF = "/home/docs/ACSJonCBonus.pdf"
HARVARD = "https://www.harvardhealth.org/medications-and-treatments/peptides-what-they-are-potential-benefits-and-safety-concerns"
WEBMD = "https://www.webmd.com/a-to-z-guides/what-are-peptides"
COLUMBIA = "https://www.columbiadoctors.org/news/what-know-about-peptides-benefits-safety-concerns"


def _peptide_payload() -> dict:
    return {
        "answer": PEPTIDE_ANSWER,
        "selected_paths": [PDF, HARVARD, WEBMD, COLUMBIA],
        "results": [
            {"path": PDF, "filename": "ACSJonCBonus.pdf", "selected": True},
            {
                "path": HARVARD,
                "host_path": HARVARD,
                "filename": "Peptides: What they are, potential benefits, and safety concerns - Harvard Health",
                "selected": True,
            },
            {
                "path": WEBMD,
                "host_path": WEBMD,
                "filename": "Peptides: Types, Health Benefits, and Uses",
                "selected": True,
            },
            {
                "path": COLUMBIA,
                "host_path": COLUMBIA,
                "filename": "Peptide Benefits & Safety Guide | ColumbiaDoctors | ColumbiaDoctors",
                "selected": True,
            },
        ],
        "assembled_context": (
            "### Source: ACSJonCBonus.pdf\nPath: ACSJonCBonus.pdf\ncrm notes\n\n"
            "Web source: Peptides: What they are, potential benefits, and safety concerns - Harvard Health\n"
            f"URL: {HARVARD}\npeptide basics\n\n"
            "Web source: Peptides: Types, Uses, and Benefits - WebMD\n"
            f"URL: {WEBMD}\npeptide uses\n\n"
            "Web source: 肽类益处与安全性指南 | 科尔尼医生 (ColumbiaDoctors)\n"
            f"URL: {COLUMBIA}\npeptide safety\n"
        ),
    }


class ChatSourceTests(unittest.TestCase):
    def test_peptide_pdf_is_dropped_and_websites_remain(self) -> None:
        payload = _peptide_payload()
        sources = chat_api.chat_sources(payload)
        paths = [row["path"] for row in sources]
        self.assertNotIn(PDF, paths)
        self.assertEqual(paths, [HARVARD, WEBMD, COLUMBIA])

    def test_collective_closer_does_not_drop_last_website(self) -> None:
        payload = _peptide_payload()
        columbia = payload["results"][-1]
        self.assertFalse(
            chat_api.source_ruled_irrelevant(PEPTIDE_ANSWER, columbia, payload["results"])
        )

    def test_dismissed_pdf_leaves_reuse_context(self) -> None:
        payload = _peptide_payload()
        kept = chat_api.chat_sources(payload)
        dropped = [row for row in payload["results"] if row["path"] not in {item["path"] for item in kept}]
        trimmed = chat_api.drop_source_context(payload["assembled_context"], dropped)
        self.assertNotIn("ACSJonCBonus.pdf", trimmed)
        self.assertIn("Harvard Health", trimmed)
        self.assertIn("ColumbiaDoctors", trimmed)


if __name__ == "__main__":
    unittest.main()
