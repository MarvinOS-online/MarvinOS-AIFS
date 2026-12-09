from __future__ import annotations

import unittest

from marvinos_common.ask_retrieval_plan import (
    collapse_spelled_letters,
    flatten_subject_tokens,
    plan_ask_retrieval,
    plan_ask_retrieval_fallback,
    question_entity_tokens,
)


class AskRetrievalPlanTests(unittest.TestCase):
    def test_flatten_splits_multiword_subject(self) -> None:
        self.assertEqual(
            flatten_subject_tokens(["john vincent", "expertise"]),
            ["john", "vincent"],
        )

    def test_spelled_org_collapses_to_tamman(self) -> None:
        self.assertIn("tamman", collapse_spelled_letters("T-A-M-M-A-N").lower())
        ents = question_entity_tokens(
            "Tell me the kind of work done for TAM and T-A-M-M-A-N."
        )
        self.assertIn("tamman", ents)
        self.assertNotIn("that", ents)
        self.assertNotIn("done", ents)

    def test_fallback_is_subject_only(self) -> None:
        plan = plan_ask_retrieval_fallback(
            "Tell me about John Vincent's professional expertise"
        )
        self.assertEqual(plan.source, "fallback")
        self.assertEqual(plan.subject_tokens[:2], ["john", "vincent"])
        self.assertFalse(plan.needs_clarification)

    def test_llm_prose_keywords_become_entity_fts(self) -> None:
        def fake_llm(model, prompt, **kwargs):
            return (
                '{"intent":"career",'
                '"subject_tokens":["john vincent"],'
                '"relevant_information":["job titles and employers","skills"],'
                '"search_keywords":"John Vincent professional experience",'
                '"semantic_query":"John Vincent professional experience",'
                '"prefer_doc_classes":["resume"],'
                '"boost_terms":[],'
                '"needs_clarification":false,'
                '"clarify_question":"",'
                '"rationale":"Need work history."}'
            )

        plan = plan_ask_retrieval(
            "Tell me about John Vincent's professional experience.",
            llm_generate=fake_llm,
            model="qwen2.5:1.5b",
            prompt_text="{{user_query}}",
        )
        self.assertEqual(plan.subject_tokens, ["john", "vincent"])
        # FTS must stay short/entity — not a restatement of the question.
        self.assertEqual(plan.search_keywords, "john vincent")
        self.assertIn("job titles", plan.semantic_query)
        self.assertFalse(plan.needs_clarification)

    def test_org_name_survives_bad_planner_keywords(self) -> None:
        def fake_llm(model, prompt, **kwargs):
            return (
                '{"intent":"work experience",'
                '"subject_tokens":["john"],'
                '"relevant_information":["kind of work done"],'
                '"search_keywords":"john work history",'
                '"semantic_query":"john work history",'
                '"prefer_doc_classes":[],'
                '"needs_clarification":false,'
                '"clarify_question":"",'
                '"rationale":"work"}'
            )

        plan = plan_ask_retrieval(
            "tell me the kind of work that John did for TAMMAN.",
            llm_generate=fake_llm,
            model="qwen2.5:1.5b",
            prompt_text="{{user_query}}",
        )
        self.assertIn("tamman", plan.subject_tokens)
        self.assertIn("tamman", plan.search_keywords.split())
        self.assertNotIn("work", plan.search_keywords.split())
        self.assertNotIn("history", plan.search_keywords.split())

    def test_clear_named_ask_does_not_clarify_away(self) -> None:
        def fake_llm(model, prompt, **kwargs):
            return (
                '{"intent":"clarify",'
                '"subject_tokens":["john","vincent"],'
                '"relevant_information":["work history"],'
                '"search_keywords":"john vincent",'
                '"semantic_query":"work history",'
                '"prefer_doc_classes":["resume"],'
                '"needs_clarification":true,'
                '"clarify_question":"What do you mean?",'
                '"rationale":"unsure"}'
            )

        plan = plan_ask_retrieval(
            "Tell me about John Vincent's professional experience.",
            llm_generate=fake_llm,
            model="qwen2.5:1.5b",
            prompt_text="{{user_query}}",
        )
        self.assertFalse(plan.needs_clarification)
        self.assertEqual(plan.search_keywords, "john vincent")


if __name__ == "__main__":
    unittest.main()
