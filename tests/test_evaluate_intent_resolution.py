from unittest.mock import patch

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from essay_agent.ai_eval._intent_resolution import IntentResolutionEvaluator
from essay_agent.graph.evaluation import evaluate_tool_usage
from essay_agent.graph.run_graph import run_multi_agent_workflow
from main import evaluate_intent_resolution, evaluate_single_prompt


class FakeTextJudgeLLM(BaseChatModel):
    """Fake judge returning plain-text structured lines (without with_structured_output)."""

    reply: str

    @property
    def _llm_type(self) -> str:
        return "fake-judge"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.reply))])

    def with_structured_output(self, schema, **kwargs):
        raise NotImplementedError("Force text fallback path in unit test")


class TestIntentResolutionUnit:
    def test_format_tool_calls_extracts_real_function_names_from_openai_messages(self):
        evaluator = IntentResolutionEvaluator(llm=FakeTextJudgeLLM(reply=""))
        openai_messages = [
            {"role": "user", "content": "find news on trump"},
            {
                "role": "assistant",
                "name": "supervisor",
                "tool_calls": [
                    {"type": "function", "id": "c1", "function": {"name": "transfer_to_work_agent", "arguments": "{}"}}
                ],
                "content": "",
            },
            {"role": "tool", "name": "transfer_to_work_agent", "tool_call_id": "c1", "content": "ok"},
            {
                "role": "assistant",
                "name": "work_agent",
                "tool_calls": [
                    {"type": "function", "id": "c2", "function": {"name": "get_related_news_tool", "arguments": '{"topic": "Trump"}'}}
                ],
                "content": "",
            },
        ]
        formatted = evaluator._format_tool_calls(openai_messages)
        assert "unknown_tool" not in formatted
        assert "Tool: supervisor" not in formatted
        assert "Tool: transfer_to_work_agent, Arguments: {}" in formatted
        assert 'Tool: get_related_news_tool, Arguments: {"topic": "Trump"}' in formatted

    def test_default_tool_definitions_match_actual_agent_tools(self):
        evaluator = IntentResolutionEvaluator(llm=FakeTextJudgeLLM(reply=""))
        names = {t["name"] for t in evaluator._get_default_tool_definitions()}
        assert {"summarize_document_tool", "get_related_news_tool", "review_tool"}.issubset(names)
        assert "document_tools" not in names

    def test_parse_text_response_handles_markdown_brackets_and_colons_in_explanation(self):
        evaluator = IntentResolutionEvaluator(llm=FakeTextJudgeLLM(reply=""))
        raw = (
            "**SCORE:** [5]\n"
            "**EXPLANATION:** The assistant resolved the query well.\n"
            "Note: It used the news tool accurately.\n"
            "Summary: All 5 items were cited.\n"
            "INTENT_DETECTED: YES\n"
            "INTENT_RESOLVED: YES\n"
            "USER_INTENT: Find 5 news articles\n"
            "AGENT_INTENT: Search news articles\n"
        )
        parsed = evaluator._parse_text_response(raw)
        assert parsed["resolution_score"] == 5.0
        assert "Note: It used the news tool accurately." in parsed["explanation"]
        assert "Summary: All 5 items were cited." in parsed["explanation"]
        assert parsed["correct_intent_detected"] is True
        assert parsed["intent_resolved"] is True

    def test_evaluator_error_returns_error_status_instead_of_silent_fail(self):
        class BrokenLLM(BaseChatModel):
            @property
            def _llm_type(self):
                return "broken"

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                raise RuntimeError("API unreachable")

            def with_structured_output(self, schema, **kwargs):
                raise NotImplementedError

        evaluator = IntentResolutionEvaluator(threshold=3, llm=BrokenLLM())
        res = evaluator(query="hi", response="hello")
        assert res["intent_resolution_result"] == "error"
        assert res["intent_resolution"] == 0.0

    def test_evaluate_single_prompt_runs_workflow_once(self):
        fake_run = {
            "messages": [],
            "openai_messages": [
                {"role": "user", "content": "Tell me about black holes in short."},
                {"role": "assistant", "name": "supervisor", "content": "Black holes trap light."},
            ],
            "final_response": "Black holes trap light.",
            "raw_state": {},
        }
        judge = IntentResolutionEvaluator(
            threshold=3,
            llm=FakeTextJudgeLLM(
                reply=(
                    "SCORE: 5\n"
                    "EXPLANATION: Clear and concise summary.\n"
                    "INTENT_DETECTED: YES\n"
                    "INTENT_RESOLVED: YES\n"
                    "USER_INTENT: Short summary of black holes\n"
                    "AGENT_INTENT: Short summary of black holes\n"
                )
            ),
        )

        with patch("main.run_multi_agent_workflow", return_value=fake_run) as mock_run:
            result = evaluate_single_prompt("Tell me about black holes in short.", evaluator=judge)

        mock_run.assert_called_once()
        assert result["response"] == "Black holes trap light."
        assert result["intent_results"]["score"] == 5.0
        assert result["intent_results"]["result"] == "pass"
        assert result["trajectory_results"]["unordered"]["score"] is True

    def test_structured_output_parse_value_error_falls_back_to_text_parser(self):
        class BrokenStructuredLLM(FakeTextJudgeLLM):
            def with_structured_output(self, schema, **kwargs):
                class BadRunnable:
                    def invoke(self, _messages):
                        raise ValueError("Invalid JSON schema output from local model")

                return BadRunnable()

        judge = IntentResolutionEvaluator(
            threshold=3,
            llm=BrokenStructuredLLM(
                reply=(
                    "SCORE: 4\n"
                    "EXPLANATION: Fallback text parser succeeded.\n"
                    "INTENT_DETECTED: YES\n"
                    "INTENT_RESOLVED: YES\n"
                    "USER_INTENT: QA\n"
                    "AGENT_INTENT: QA\n"
                )
            ),
        )
        res = judge(query="Explain gravity", response="Gravity curves spacetime.")
        assert res["intent_resolution"] == 4.0
        assert res["intent_resolution_result"] == "pass"
        assert "Fallback text parser succeeded." in res["intent_resolution_reason"]


@pytest.mark.integration
class TestEvaluateIntentResolutionLiveRun:
    def test_evaluate_intent_resolution_real_workflow_execution(self):
        user_message = "find 5 related news articles on trump , then review the summary for accuracy and coherence."
        run_result = run_multi_agent_workflow(user_message)
        tool_calls, _ = evaluate_tool_usage(user_message, outputs=run_result["openai_messages"])
        result = evaluate_intent_resolution(user_message, run_result["final_response"], tool_calls)

        assert result["score"] >= 3
        assert result["result"] == "pass"
        assert len(result["explanation"]) > 0
