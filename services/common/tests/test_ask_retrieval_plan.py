from __future__ import annotations

import unittest

from marvinos_common.ask_retrieval_plan import (
    WEB_RAG_CLARIFY,
    collapse_spelled_letters,
    flatten_subject_tokens,
    heuristic_search_target,
    is_search_choice_clarify,
    parse_search_choice,
    plan_ask_retrieval,
    plan_ask_retrieval_fallback,
    question_entity_tokens,
    plan_from_mapping,
    spoken_acknowledgment,
    web_research_query,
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

    def test_planner_keeps_spoken_acknowledgment(self) -> None:
        def fake_llm(model, prompt, **kwargs):
            return (
                '{"intent":"lookup",'
                '"subject_tokens":["john","vincent"],'
                '"relevant_information":["employers"],'
                '"search_keywords":"john vincent",'
                '"semantic_query":"employers",'
                '"prefer_doc_classes":["resume"],'
                '"needs_clarification":false,'
                '"clarify_question":"",'
                '"acknowledgment":"I will look up John Vincent employers.",'
                '"rationale":"named person"}'
            )

        plan = plan_ask_retrieval(
            "Where has John Vincent worked?",
            llm_generate=fake_llm,
            model="qwen2.5:1.5b",
            prompt_text="{{user_query}}",
        )
        self.assertEqual(plan.acknowledgment, "I will look up John Vincent employers.")
        self.assertEqual(
            spoken_acknowledgment("Where has John Vincent worked?", plan),
            "I will look up John Vincent employers.",
        )

    def test_planner_ack_that_answers_weather_is_replaced(self) -> None:
        def fake_llm(model, prompt, **kwargs):
            return (
                '{"intent":"weather inquiry",'
                '"subject_tokens":["philadelphia","weather"],'
                '"relevant_information":["weather in Philadelphia"],'
                '"search_keywords":"philadelphia weather",'
                '"semantic_query":"philadelphia weather",'
                '"prefer_doc_classes":[],'
                '"needs_clarification":false,'
                '"clarify_question":"",'
                '"acknowledgment":"The weather in Philadelphia is currently sunny with a high of 75 degrees.",'
                '"rationale":"public fact",'
                '"search_target":"web"}'
            )

        plan = plan_ask_retrieval(
            "tell me about the weather in Philadelphia",
            llm_generate=fake_llm,
            model="qwen2.5:1.5b",
            prompt_text="{{user_query}}",
        )
        self.assertEqual(plan.acknowledgment, "")
        self.assertEqual(
            spoken_acknowledgment("tell me about the weather in Philadelphia", plan),
            "I'll search the web for tell me about the weather in Philadelphia.",
        )

    def test_prepared_plan_round_trips_for_reuse(self) -> None:
        plan = plan_ask_retrieval_fallback("grocery spending last month")
        restored = plan_from_mapping(plan.as_status())
        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.search_keywords, plan.search_keywords)
        self.assertEqual(restored.semantic_query, plan.semantic_query)
        self.assertFalse(restored.needs_clarification)

    def test_fallback_acknowledgment_restates_the_question(self) -> None:
        plan = plan_ask_retrieval_fallback("grocery spending last month")
        self.assertEqual(
            spoken_acknowledgment("grocery spending last month", plan),
            "I'll look through your files for grocery spending last month.",
        )

    def test_public_linux_questions_are_web(self) -> None:
        self.assertEqual(
            heuristic_search_target("How has the adoption of Linux been?"),
            ("web", False),
        )
        self.assertEqual(
            heuristic_search_target("tell me the history of Linux"),
            ("web", False),
        )
        self.assertEqual(
            heuristic_search_target("Where is my Acme invoice?"),
            ("rag", False),
        )
        self.assertEqual(
            heuristic_search_target("Where has John Vincent worked?"),
            ("rag", True),
        )
        self.assertEqual(
            heuristic_search_target("Can you show me pictures of trees?"),
            ("rag", False),
        )
        self.assertEqual(
            heuristic_search_target(
                "all the files that contain pictures of trees"
            ),
            ("rag", False),
        )

    def test_web_query_keeps_the_asked_adoption_facet(self) -> None:
        query = web_research_query(
            "How has the adoption of Linux been?",
            subject_tokens=["linux", "adoption"],
            semantic_query="linux adoption Linux adoption history",
        )
        self.assertEqual(query, "How has the adoption of Linux been?")
        self.assertNotIn("history", query.lower())

    def test_thin_web_follow_up_keeps_the_prior_subject(self) -> None:
        query = web_research_query(
            "tell me more",
            subject_tokens=["linux"],
            semantic_query="linux adoption",
        )
        self.assertIn("linux", query.lower())

    def test_search_choice_question_names_local_files_and_the_internet(self) -> None:
        self.assertEqual(
            WEB_RAG_CLARIFY,
            "Do you wish me to search local files, the internet, or both?",
        )
        self.assertTrue(is_search_choice_clarify(WEB_RAG_CLARIFY))
        self.assertTrue(
            is_search_choice_clarify(
                "Do you want me to do a web search, a RAG search, or both?"
            )
        )
        self.assertEqual(parse_search_choice("local files"), "rag")
        self.assertEqual(parse_search_choice("the internet"), "web")
        self.assertEqual(parse_search_choice("both"), "both")


if __name__ == "__main__":
    unittest.main()
