"""Ask routing for casual chat, public web questions, and web query text."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

_COMMON = Path(__file__).resolve().parents[1]
_FILE_API = Path(__file__).resolve().parents[2] / "file_api"
for path in (_COMMON, _FILE_API):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))


class AskChatRoutingTests(unittest.TestCase):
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

    def test_linux_history_is_not_casual_chat(self) -> None:
        import main as file_api

        self.assertFalse(file_api._is_casual_chat_intent("tell me the history of Linux"))
        self.assertFalse(file_api._is_casual_chat_intent("tell me the history of linux"))
        self.assertFalse(file_api._is_casual_chat_intent("How has the adoption of Linux been?"))
        self.assertTrue(file_api._is_casual_chat_intent("hello"))
        self.assertTrue(file_api._is_casual_chat_intent("thanks"))
        self.assertTrue(file_api._is_casual_chat_intent("tell me a joke"))
        self.assertTrue(file_api._is_casual_chat_intent("sounds good"))
        self.assertTrue(
            file_api._is_casual_chat_intent(
                "Well that sounds cold to me, does it sound cold to you?"
            )
        )
        self.assertTrue(
            file_api._is_casual_chat_intent(
                "that's not a picture of a tree, that's a picture of a metal thing"
            )
        )
        self.assertFalse(file_api._is_casual_chat_intent("tell me about the weather in Philadelphia tonight"))
        self.assertFalse(file_api._is_casual_chat_intent("what about tomorrow?"))
        self.assertFalse(file_api._is_casual_chat_intent("show me a picture with a tree in it"))

    def test_public_adoption_overrides_a_file_plan(self) -> None:
        import main as file_api

        plan = SimpleNamespace(
            source="llm",
            search_target="rag",
            search_target_unsure=False,
        )
        decided = file_api._plan_search_target(
            "How has the adoption of Linux been?",
            plan,
        )
        self.assertEqual(decided.search_target, "web")
        self.assertFalse(decided.search_target_unsure)

    def test_person_question_still_asks_when_source_is_unclear(self) -> None:
        import main as file_api

        plan = SimpleNamespace(
            source="llm",
            search_target="rag",
            search_target_unsure=False,
        )
        decided = file_api._plan_search_target(
            "Where has John Vincent worked?",
            plan,
        )
        self.assertEqual(decided.search_target, "rag")
        self.assertTrue(decided.search_target_unsure)

    def test_pictures_of_trees_stay_on_local_files(self) -> None:
        import main as file_api

        plan = SimpleNamespace(
            source="llm",
            search_target="web",
            search_target_unsure=False,
        )
        decided = file_api._plan_search_target(
            "Can you show me pictures of trees?",
            plan,
        )
        self.assertEqual(decided.search_target, "rag")
        self.assertFalse(decided.search_target_unsure)
        self.assertFalse(file_api._is_open_intent("Can you show me pictures of trees?"))
        self.assertFalse(
            file_api._is_open_intent(
                "Hey, can you show me pictures of trees from the file system here that's local?"
            )
        )

    def test_narrow_followup_reruns_the_original_file_search(self) -> None:
        import main as file_api

        req = file_api.AskRequest(
            question="I like the trees to be the main stuff.",
            mode="auto",
            history=[
                {
                    "role": "user",
                    "content": "all the files that contain pictures of trees.",
                },
                {
                    "role": "assistant",
                    "content": (
                        "Could you help me narrow it down by specifying if you're "
                        "looking for trees in a natural setting?"
                    ),
                },
            ],
        )
        rewritten = file_api._rewrite_narrow_followup(req)
        self.assertIn("pictures of trees", rewritten.question)
        self.assertIn("main stuff", rewritten.question)
        self.assertEqual(rewritten.mode, "both")
        self.assertTrue(rewritten.search_again)
        self.assertFalse(file_api._is_casual_chat_intent(rewritten.question))


if __name__ == "__main__":
    unittest.main()
