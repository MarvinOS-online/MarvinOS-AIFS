from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_RANKER_MAIN = Path(__file__).resolve().parents[2] / "ranker" / "main.py"


def _load_ranker():
    spec = importlib.util.spec_from_file_location("marvinos_ranker_main", _RANKER_MAIN)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PairwiseBubbleRankTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ranker = _load_ranker()

    def test_bubble_sort_orders_by_compare(self) -> None:
        ranker = self.ranker
        resume = ranker.Candidate(
            path="/tmp/resume-wipro.docx",
            filename="resume-wipro.docx",
            summary="John C. Vincent Principal DevOps Engineer",
            rag_score=0.2,
        )
        noise = ranker.Candidate(
            path="/tmp/facebook.html",
            filename="facebook.html",
            summary="random john comment",
            rag_score=0.9,
        )

        def compare(_q, a, b):
            return "resume" in (b.filename or "") and "resume" not in (a.filename or "")

        ordered, n = ranker.bubble_sort_candidates(
            "John's professional experience",
            [noise, resume],
            compare=compare,
        )
        self.assertGreaterEqual(n, 1)
        self.assertEqual(ordered[0].path, resume.path)
        self.assertEqual(ordered[1].path, noise.path)

    def test_parse_ab_choice(self) -> None:
        ranker = self.ranker
        self.assertEqual(ranker._parse_ab_choice("B"), "B")
        self.assertEqual(ranker._parse_ab_choice("a\nreason"), "A")
        self.assertEqual(ranker._parse_ab_choice("I pick B."), "B")
        self.assertIsNone(ranker._parse_ab_choice(""))


if __name__ == "__main__":
    unittest.main()
