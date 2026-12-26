"""Model role changes keep chat switches cheap and warn before a RAG rebuild."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

_COMMON = Path(__file__).resolve().parents[1]
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))

from marvinos_common.model_roles import (  # noqa: E402
    RAG_REBUILD_WARNING,
    current_role_models,
    rebuild_warning,
    write_role_model,
)
from marvinos_common.sidecar import find_matching_sidecar, write_sidecar  # noqa: E402


class ModelRoleTests(unittest.TestCase):
    def test_rag_warning_mentions_fleet_reindex(self) -> None:
        warning = rebuild_warning("rag")
        self.assertEqual(warning, RAG_REBUILD_WARNING)
        self.assertIn("fleet", warning)
        self.assertIn("hours to days", warning)
        self.assertEqual(rebuild_warning("chat"), "")

    def test_write_role_model_updates_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "system.env"
            path.write_text("ANSWER_MODEL=qwen2.5:7b\nEMBEDDING_MODEL=qwen3-embedding:0.6b\n", encoding="utf-8")
            write_role_model("chat", "qwen2.5:1.5b", path)
            models = current_role_models(path)
            self.assertEqual(models["chat"], "qwen2.5:1.5b")
            self.assertEqual(models["rag"], "qwen3-embedding:0.6b")
            self.assertIn("ANSWER_MODEL=qwen2.5:1.5b", path.read_text(encoding="utf-8"))

    def test_sidecar_from_another_embedding_model_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notes.txt"
            path.write_text("hello", encoding="utf-8")
            write_sidecar(
                path,
                sha256="abc",
                model="qwen3-embedding:0.6b",
                chunks=[{"text": "hello", "vector": [0.1, 0.2]}],
            )
            matched = find_matching_sidecar(path, "abc", expected_model="qwen3-embedding:0.6b")
            self.assertIsNotNone(matched)
            skipped = find_matching_sidecar(path, "abc", expected_model="other-embed:1b")
            self.assertIsNone(skipped)


if __name__ == "__main__":
    unittest.main()
