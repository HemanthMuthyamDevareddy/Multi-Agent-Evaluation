from unittest.mock import patch

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from essay_agent.graph.evaluation import (
    evaluate_tool_usage,
    extract_messages_from_chunks,
    get_reference_outputs,
    run_trajectory_evaluations,
)
from essay_agent.graph.multi_agent_graph import create_multi_agent_graph
from essay_agent.graph.run_graph import (
    extract_final_assistant_response,
    messages_to_openai_trajectory,
    run_multi_agent_workflow,
)
from essay_agent.llm.llm_proxy import FallbackChatModel


class ScriptedChatModel(BaseChatModel):
    """Deterministic scripted chat model supporting bind_tools for offline graph tests."""

    responses: list
    idx: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        return self.bind(
            tools=[
                {"type": "function", "function": {"name": getattr(t, "name", str(t))}}
                for t in tools
            ]
        )

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if self.idx >= len(self.responses):
            raise IndexError("ScriptedChatModel ran out of scripted responses")
        msg = self.responses[self.idx]
        self.idx += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])


class FailingChatModel(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return "failing"

    def bind_tools(self, tools, **kwargs):
        return self.bind(
            tools=[
                {"type": "function", "function": {"name": getattr(t, "name", str(t))}}
                for t in tools
            ]
        )

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise RuntimeError("Simulated primary model outage")


class TestTrajectoryExtractionAndMatching:
    def test_extract_messages_from_chunks_deduplicates_subgraph_rollups(self):
        user_msg = HumanMessage(content="find news on walmart", id="msg-1")
        ai_handoff = AIMessage(
            content="",
            name="supervisor",
            id="msg-2",
            tool_calls=[{"name": "transfer_to_work_agent", "args": {}, "id": "call-1", "type": "tool_call"}],
        )
        tool_handoff = ToolMessage(
            content="Successfully transferred to work_agent",
            name="transfer_to_work_agent",
            tool_call_id="call-1",
            id="msg-3",
        )
        ai_final = AIMessage(
            content=[{"type": "text", "text": "Here are 5 Walmart news articles.", "extras": {"signature": "sig"}}],
            name="supervisor",
            id="msg-4",
        )

        # Simulate nested subgraphs=True stream chunks emitting duplicate snapshots
        chunks = [
            (("supervisor:1",), {"agent": {"messages": [user_msg, ai_handoff]}}),
            (("supervisor:1",), {"tools": {"messages": [tool_handoff]}}),
            ((), {"supervisor": {"messages": [user_msg, ai_handoff, tool_handoff, ai_final]}}),
            {"supervisor": {"messages": [user_msg, ai_handoff, tool_handoff, ai_final]}},
        ]

        outputs = extract_messages_from_chunks(chunks)
        assert len(outputs) == 4
        assert [m["role"] for m in outputs] == ["user", "assistant", "tool", "assistant"]
        assert outputs[1]["tool_calls"][0]["function"]["name"] == "transfer_to_work_agent"
        assert outputs[3]["content"] == "Here are 5 Walmart news articles."

    def test_manual_fallback_handles_dict_tool_calls(self):
        user_msg = HumanMessage(content="hi", id="m1")
        ai_msg = AIMessage(
            content=[{"type": "text", "text": "Calling news"}],
            name="work_agent",
            id="m2",
            tool_calls=[{"name": "get_related_news_tool", "args": {"topic": "walmart"}, "id": "c1", "type": "tool_call"}],
        )
        with patch("essay_agent.graph.run_graph.convert_to_openai_messages", side_effect=RuntimeError("force fallback")):
            outputs = messages_to_openai_trajectory([user_msg, ai_msg])

        assert len(outputs) == 2
        assert outputs[1]["content"] == "Calling news"
        assert outputs[1]["tool_calls"][0]["function"]["name"] == "get_related_news_tool"
        assert outputs[1]["tool_calls"][0]["function"]["arguments"] == '{"topic": "walmart"}'

    def test_extract_final_assistant_response_skips_handoffs_and_empty_messages(self):
        msgs = [
            HumanMessage(content="Summarize PDF", id="1"),
            AIMessage(content="", name="supervisor", id="2", tool_calls=[{"name": "transfer_to_work_agent", "args": {}, "id": "c1", "type": "tool_call"}]),
            AIMessage(content="Transferring back to supervisor", name="work_agent", id="3"),
            AIMessage(content="Final concise summary.", name="supervisor", id="4"),
        ]
        assert extract_final_assistant_response(msgs) == "Final concise summary."

    def test_override_matchers_handle_missing_or_none_args_safely(self):
        reference = [
            {"role": "user", "content": "news"},
            {
                "role": "assistant",
                "tool_calls": [{"type": "function", "id": "c1", "function": {"name": "get_related_news_tool", "arguments": '{"topic": "Trump"}'}}],
                "content": "",
            },
        ]
        actual_missing_topic = [
            {"role": "user", "content": "news"},
            {
                "role": "assistant",
                "tool_calls": [{"type": "function", "id": "c2", "function": {"name": "get_related_news_tool", "arguments": "{}"}}],
                "content": "",
            },
        ]
        results = run_trajectory_evaluations(actual_missing_topic, reference, "news")
        assert results["unordered_with_overrides"] is not None
        assert results["unordered_with_overrides"]["score"] is False

        actual_case_insensitive = [
            {"role": "user", "content": "news"},
            {
                "role": "assistant",
                "tool_calls": [{"type": "function", "id": "c3", "function": {"name": "get_related_news_tool", "arguments": '{"topic": "trump"}'}}],
                "content": "",
            },
        ]
        results_match = run_trajectory_evaluations(actual_case_insensitive, reference, "news")
        assert results_match["unordered_with_overrides"]["score"] is True

    def test_evaluate_tool_usage_does_not_rerun_when_outputs_provided(self):
        ref = get_reference_outputs()["Tell me about black holes in short."]
        with patch("essay_agent.graph.evaluation.run_multi_agent_workflow") as mock_run:
            outputs, results = evaluate_tool_usage("Tell me about black holes in short.", outputs=ref)
        mock_run.assert_not_called()
        assert len(outputs) == 2
        assert all(results[m]["score"] is True for m in results)

    def test_scripted_multi_agent_news_workflow_and_fallback(self):
        scripted_backup = ScriptedChatModel(
            responses=[
                # Supervisor delegates to work_agent
                AIMessage(
                    content="",
                    id="a1",
                    tool_calls=[{"name": "transfer_to_work_agent", "args": {}, "id": "call-sup-1", "type": "tool_call"}],
                ),
                # Work agent calls get_related_news_tool
                AIMessage(
                    content="",
                    id="a2",
                    tool_calls=[{"name": "get_related_news_tool", "args": {"topic": "walmart"}, "id": "call-news-1", "type": "tool_call"}],
                ),
                # Work agent finishes after tool result
                AIMessage(content="Top Walmart article: Walmart expands delivery.", id="a3"),
                # Supervisor gives final reply after synthetic transfer_back_to_supervisor
                AIMessage(content="Here are the Walmart news articles.", id="a4"),
            ]
        )
        resilient_model = FallbackChatModel(primary=FailingChatModel(), backups=[scripted_backup])
        graph = create_multi_agent_graph(llm=resilient_model)

        with patch(
            "essay_agent.agents.work_agent.get_related_news",
            return_value=[{"title": "Walmart expands delivery", "summary": "Details", "source": "News", "date": "1d ago", "link": "https://example.com"}],
        ):
            run_result = run_multi_agent_workflow("find 5 related news articles on walmart", graph=graph)

        assert run_result["final_response"] == "Here are the Walmart news articles."
        _, trajectory_results = evaluate_tool_usage(
            "find 5 related news articles on walmart",
            outputs=run_result["openai_messages"],
        )
        assert trajectory_results["unordered_with_overrides"]["score"] is True
        assert trajectory_results["subset"]["score"] is True
        assert trajectory_results["superset"]["score"] is True

    def test_tool_call_normalizer_recovers_textual_handoff_and_worker_calls(self):
        from essay_agent.llm.llm_proxy import ToolCallNormalizingChatModel

        textual_model = ScriptedChatModel(
            responses=[
                AIMessage(content='{"name": "transfer_to_work_agent", "arguments": {"query": "walmart"}}', id="t1"),
                AIMessage(content='<tool_call>\n{"name": "get_related_news_tool", "arguments": {"topic": "walmart"}}\n</tool_call>', id="t2"),
                AIMessage(content="Top Walmart article: Walmart expands delivery.", id="t3"),
                AIMessage(content="Here are the Walmart news articles.", id="t4"),
            ]
        )
        wrapped = ToolCallNormalizingChatModel(inner=textual_model)
        graph = create_multi_agent_graph(llm=wrapped)

        with patch(
            "essay_agent.agents.work_agent.get_related_news",
            return_value=[{"title": "Walmart expands delivery", "summary": "Details", "source": "News", "date": "1d ago", "link": "https://example.com"}],
        ):
            run_result = run_multi_agent_workflow("find 5 related news articles on walmart", graph=graph)

        assert run_result["final_response"] == "Here are the Walmart news articles."
        _, trajectory_results = evaluate_tool_usage(
            "find 5 related news articles on walmart",
            outputs=run_result["openai_messages"],
        )
        assert trajectory_results["unordered_with_overrides"]["score"] is True


@pytest.mark.integration
class TestTrajectoryEvaluationsLiveRun:
    def test_trump_trajectory_evaluation_live(self):
        user_message = "find 5 related news articles on trump , then review the summary for accuracy and coherence."
        actual_outputs, results = evaluate_tool_usage(user_message)
        assert len(actual_outputs) > 0
        assert results["unordered_with_overrides"]["score"] is True

    def test_walmart_trajectory_evaluation_live(self):
        user_message = "find 5 related news articles on walmart"
        actual_outputs, results = evaluate_tool_usage(user_message)
        assert len(actual_outputs) > 0
        assert results["unordered_with_overrides"]["score"] is True
