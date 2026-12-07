from unittest.mock import patch

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from essay_agent.ai_eval._intent_resolution import IntentResolutionEvaluator
from essay_agent.ai_eval.benchmark import (
    judge_run_records,
    load_run_records,
    run_agent_tasks,
    run_single_model_benchmark,
    summarize_usage,
)
from essay_agent.ai_eval.tasks import BENCHMARK_TASKS, build_reference_trajectory, describe_expected_behavior
from essay_agent.graph.evaluation import evaluate_tool_usage
from essay_agent.graph.multi_agent_graph import create_multi_agent_graph
from essay_agent.graph.run_graph import run_multi_agent_workflow
from essay_agent.llm.usage import track_usage
from tests.test_metrics_and_benchmark import ConstantAnswerChatModel
from tests.test_trajectory_evaluations import ScriptedChatModel

_NEWS = [{"title": "EV sales rise", "summary": "Sales up 20%", "source": "Wire", "date": "1d ago", "link": "https://ev.test"}]


class CapturingTextJudge(BaseChatModel):
    """Plain-text judge that records the prompt it was given."""

    reply: str
    seen: list = []

    @property
    def _llm_type(self) -> str:
        return "capturing-judge"

    def with_structured_output(self, schema, **kwargs):
        raise NotImplementedError

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append("\n".join(str(m.content) for m in messages))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.reply))])


def test_news_review_workflow_uses_seven_calls_and_matches_reference_trajectory():
    model = ScriptedChatModel(
        responses=[
            AIMessage(content="", id="s1", tool_calls=[{"name": "transfer_to_work_agent", "args": {}, "id": "h1", "type": "tool_call"}]),
            AIMessage(content="", id="w1", tool_calls=[{"name": "get_related_news_tool", "args": {"topic": "electric vehicles"}, "id": "n1", "type": "tool_call"}]),
            AIMessage(content="1. EV sales rise (Wire, 1d ago) https://ev.test", id="w2"),
            AIMessage(content="", id="s2", tool_calls=[{"name": "transfer_to_review_agent", "args": {}, "id": "h2", "type": "tool_call"}]),
            AIMessage(content="", id="r1", tool_calls=[{"name": "review_tool", "args": {"content": "1. EV sales rise"}, "id": "rv1", "type": "tool_call"}]),
            AIMessage(content="VERDICTS: Relevance: Good", id="critic"),  # critic_review call inside review_tool
            AIMessage(content="Articles: EV sales rise. Review: relevant and clear.", id="s3"),
        ]
    )
    graph = create_multi_agent_graph(llm=model)
    task = next(t for t in BENCHMARK_TASKS if t.task_id == "T10")

    with patch("essay_agent.agents.work_agent.get_related_news", return_value=_NEWS), track_usage() as usage:
        run_res = run_multi_agent_workflow(task.prompt, graph=graph)

    # review_tool has return_direct=True: review_agent makes no extra call after the tool (7 calls, was 8).
    assert usage.snapshot()["calls"] == 7
    assert model.idx == 7
    assert run_res["final_response"] == "Articles: EV sales rise. Review: relevant and clear."
    _, traj = evaluate_tool_usage(task.prompt, reference_outputs=build_reference_trajectory(task), outputs=run_res["openai_messages"])
    assert traj["unordered_with_overrides"]["score"] is True


def test_judge_sees_tool_outputs_and_expected_behaviour_and_caps_score_by_failed_checks():
    judge_llm = CapturingTextJudge(
        reply=(
            "USER_INTENT: news\nAGENT_INTENT: news\nTOOLS_EXECUTED: YES\nREVIEW_DONE: N/A\n"
            "GROUNDED: NO\nCOMPLETE: YES\nERRORS_REPORTED: N/A\n"
            "EXPLANATION: One link is not in the tool output.\nINTENT_DETECTED: YES\nINTENT_RESOLVED: NO\nSCORE: 5\n"
        )
    )
    judge = IntentResolutionEvaluator(threshold=3, llm=judge_llm)
    trajectory = [
        {"role": "user", "content": "find news on EVs"},
        {"role": "assistant", "name": "work_agent", "content": "", "tool_calls": [
            {"type": "function", "id": "c1", "function": {"name": "get_related_news_tool", "arguments": '{"topic": "EVs"}'}}]},
        {"role": "tool", "name": "get_related_news_tool", "tool_call_id": "c1", "content": "UNIQUE_TOOL_OUTPUT_MARKER"},
        {"role": "tool", "name": "transfer_to_work_agent", "tool_call_id": "c0", "content": "Successfully transferred"},
    ]
    task = next(t for t in BENCHMARK_TASKS if t.task_id == "T05")
    res = judge(query=task.prompt, response="EV news ...", tool_calls=trajectory, expected_behavior=describe_expected_behavior(task))

    prompt = judge_llm.seen[-1]
    assert "UNIQUE_TOOL_OUTPUT_MARKER" in prompt
    assert "Successfully transferred" not in prompt  # hand-off results are noise, not shown
    assert "get_related_news_tool(topic about 'walmart')" in prompt
    assert res["checks"]["grounded"] is False and res["checks"]["review_done"] is True
    assert res["intent_resolution"] == 2.0  # judge said 5, GROUNDED: NO caps it at 2
    assert res["intent_resolution_result"] == "fail"


def test_saved_runs_are_judged_without_running_the_agent_again(tmp_path):
    qa_tasks = [t for t in BENCHMARK_TASKS if t.category == "general_qa"][:2]
    agent = ConstantAnswerChatModel()
    records = run_agent_tasks(agent, model_name="agent", tasks=qa_tasks, runs_dir=tmp_path)
    assert sorted(p.name for p in tmp_path.glob("*.json")) == ["T01.json", "T02.json"]
    assert all(r["usage"]["agent"]["calls"] == 1 for r in records)

    loaded = load_run_records(tmp_path)
    judge_a, judge_b = ConstantAnswerChatModel(), ConstantAnswerChatModel()
    with patch("essay_agent.ai_eval.benchmark.run_multi_agent_workflow") as mock_run:
        judged = judge_run_records(loaded, {"a": judge_a, "b": judge_b}, tasks=qa_tasks, runs_dir=tmp_path, parallel=True)
    mock_run.assert_not_called()
    assert all(r["judgments"]["a"]["result"] == "pass" and r["judgments"]["b"]["score"] == 5.0 for r in judged)

    usage = summarize_usage(judged)
    assert usage["agent"]["calls"] == 2
    assert usage["judges"]["a"]["calls"] == 2 and usage["judges"]["b"]["calls"] == 2
    assert usage["total"]["calls"] == 6

    # Judgments are persisted, so a later process can read them.
    assert load_run_records(tmp_path)[0]["judgments"]["b"]["result"] == "pass"

    # Resume: tasks already saved are reused, not re-run.
    with patch("essay_agent.ai_eval.benchmark.run_multi_agent_workflow") as mock_run:
        resumed = run_agent_tasks(agent, model_name="agent", tasks=qa_tasks, runs_dir=tmp_path, skip_existing=True)
    mock_run.assert_not_called()
    assert [r["task_id"] for r in resumed] == ["T01", "T02"]

    summary = run_single_model_benchmark("agent", judge_llm=judge_a, judge_name="a", tasks=qa_tasks, records=loaded)
    assert summary["task_success_rate"] == 1.0
    assert summary["usage"]["total"]["calls"] >= 6


def test_parallel_agent_tasks_keep_task_order_and_count_usage_per_task(tmp_path):
    qa_tasks = [t for t in BENCHMARK_TASKS if t.category == "general_qa"]
    records = run_agent_tasks(ConstantAnswerChatModel(), model_name="agent", tasks=qa_tasks, runs_dir=tmp_path, workers=4)
    assert [r["task_id"] for r in records] == [t.task_id for t in qa_tasks]
    assert all(r["usage"]["agent"]["calls"] == 1 for r in records)  # usage does not leak between threads


def test_shared_throttle_keeps_any_60s_window_under_the_limit():
    import threading

    import essay_agent.llm.llm_proxy as proxy

    key = "test-rpm"
    # 0.02s spacing scaled up: 1.6s spacing allows at most ceil(60 / 1.6) = 38 starts per 60s (limit 40).
    threads = [threading.Thread(target=proxy._shared_throttle, args=(key, 0.02)) for _ in range(60)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stats = proxy.throttle_stats(key, window_seconds=0.02 * 37.5)
    assert stats["requests"] == 60
    assert stats["peak_per_0s"] <= 38


def test_empty_model_output_raises_and_is_not_cached(tmp_path):
    import pytest

    from essay_agent.tools.document_tools import EmptyModelOutputError, summarize_document

    class EmptyLLM(BaseChatModel):
        @property
        def _llm_type(self) -> str:
            return "empty"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", response_metadata={"finish_reason": "length"}))])

    allowed = tmp_path / "docs"
    allowed.mkdir()
    (allowed / "big.txt").write_text("Paragraph line.\n" * 6000, encoding="utf-8")
    cache_dir = tmp_path / "cache"
    with pytest.raises(EmptyModelOutputError, match="finish_reason=length"):
        summarize_document(str(allowed / "big.txt"), llm=EmptyLLM(), allowed_dir=allowed, cache_dir=cache_dir)
    assert not cache_dir.exists() or not list(cache_dir.glob("*.json"))
