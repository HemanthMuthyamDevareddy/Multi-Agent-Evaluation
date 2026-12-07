import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from essay_agent.ai_eval.benchmark import (
    evaluate_cross_model_and_self_bias,
    run_single_model_benchmark,
    validate_judge_against_human_labels,
)
from essay_agent.ai_eval.metrics import (
    EvaluationSample,
    compute_judge_reliability,
    compute_self_enhancement_bias,
    compute_task_success,
)
from essay_agent.ai_eval.tasks import BENCHMARK_TASKS, build_reference_trajectory


class ConstantAnswerChatModel(BaseChatModel):
    """Offline chat model that responds directly or echoes judge score."""

    answer_text: str = "Concise verified response."
    judge_reply: str = (
        "SCORE: 5\n"
        "EXPLANATION: Addressed intent completely.\n"
        "INTENT_DETECTED: YES\n"
        "INTENT_RESOLVED: YES\n"
        "USER_INTENT: Answer task\n"
        "AGENT_INTENT: Answer task\n"
    )

    @property
    def _llm_type(self) -> str:
        return "constant-offline"

    def bind_tools(self, tools, **kwargs):
        return self.bind(
            tools=[
                {"type": "function", "function": {"name": getattr(t, "name", str(t))}}
                for t in tools
            ]
        )

    def with_structured_output(self, schema, **kwargs):
        raise NotImplementedError("Use plain text judge output in unit test")

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        combined = "\n".join(str(m.content) for m in messages)
        if "Evaluate the following interaction:" in combined:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.judge_reply))])
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.answer_text, name="supervisor"))])


class TestBenchmarkTaskSuite:
    def test_twenty_tasks_defined_with_unique_ids_and_valid_references(self):
        assert len(BENCHMARK_TASKS) == 20
        ids = [t.task_id for t in BENCHMARK_TASKS]
        assert len(set(ids)) == 20
        categories = {t.category for t in BENCHMARK_TASKS}
        assert {"general_qa", "news", "news_review", "pdf_qa", "pdf_review", "boundary_refusal", "boundary_missing"} == categories

        for task in BENCHMARK_TASKS:
            ref = build_reference_trajectory(task)
            assert ref[0]["role"] == "user"
            assert ref[0]["content"] == task.prompt
            tool_names = [
                tc["function"]["name"]
                for m in ref
                for tc in m.get("tool_calls", [])
            ]
            assert tuple(tool_names) == task.expected_tools

    def test_hard_tasks_have_answer_keys_and_valid_references(self):
        import json

        from essay_agent.ai_eval.tasks import ALL_TASKS, HARD_TASKS, describe_expected_behavior

        assert [t.task_id for t in HARD_TASKS] == [f"T{i}" for i in range(21, 41)]
        assert len({t.task_id for t in ALL_TASKS}) == 40
        for task in HARD_TASKS:
            assert describe_expected_behavior(task) == task.expected_behavior
            assert "PASS only if" in task.expected_behavior
            ref = build_reference_trajectory(task)
            calls = [tc["function"] for m in ref for tc in m.get("tool_calls", [])]
            assert tuple(c["name"] for c in calls) == task.expected_tools
            for c in calls:
                json.loads(c["arguments"])  # Windows paths must stay valid JSON


class TestTaskSuccessMetric:
    def test_task_success_requires_intent_valid_response_and_trajectory(self):
        passing = compute_task_success(
            intent_score=4.0,
            intent_threshold=3.0,
            intent_result="pass",
            final_response="Here is your summary.",
            trajectory_results={"unordered_with_overrides": {"score": True}},
        )
        assert passing["task_success"] is True

        fail_traj = compute_task_success(
            intent_score=5.0,
            intent_threshold=3.0,
            intent_result="pass",
            final_response="Here is your summary.",
            trajectory_results={"unordered_with_overrides": {"score": False}},
        )
        assert fail_traj["task_success"] is False

        fail_empty = compute_task_success(
            intent_score=5.0,
            intent_threshold=3.0,
            intent_result="pass",
            final_response="No response generated",
        )
        assert fail_empty["task_success"] is False

        fail_intent = compute_task_success(
            intent_score=2.0,
            intent_threshold=3.0,
            intent_result="fail",
            final_response="Attempted answer.",
        )
        assert fail_intent["task_success"] is False


class TestJudgeReliabilityMetrics:
    def test_reliability_formula_exact_agreement_kappa_and_f1(self):
        # 24 labeled items: tp=15, tn=6, fp=2, fn=1 -> agreement=87.5%, kappa~=0.71, f1~=0.91
        human = [True] * 16 + [False] * 8
        judge = [True] * 15 + [False] * 1 + [True] * 2 + [False] * 6

        rel = compute_judge_reliability(human, judge)
        assert rel["n"] == 24
        assert rel["percent_agreement"] == pytest.approx(87.5, abs=1e-4)
        assert rel["cohens_kappa"] == pytest.approx(0.7097, abs=1e-3)
        assert rel["f1_score"] == pytest.approx(0.9091, abs=1e-3)
        assert rel["confusion_matrix"] == {"tp": 15, "tn": 6, "fp": 2, "fn": 1}

    def test_reliability_handles_perfect_constant_and_zero_positive_edge_cases(self):
        perfect = compute_judge_reliability([True, True, True], [True, True, True])
        assert perfect["percent_agreement"] == 100.0
        assert perfect["cohens_kappa"] == 1.0
        assert perfect["f1_score"] == 1.0

        all_neg = compute_judge_reliability([False, False], [False, False])
        assert all_neg["percent_agreement"] == 100.0
        assert all_neg["cohens_kappa"] == 1.0
        assert all_neg["f1_score"] == 0.0

        with pytest.raises(ValueError):
            compute_judge_reliability([], [])
        with pytest.raises(ValueError):
            compute_judge_reliability([True], [True, False])


class TestSelfEnhancementBiasMetric:
    def test_bias_within_and_exceeding_five_percent_threshold(self):
        # 25 tasks with 1 disagreement -> 4.0% gap (< 5%)
        self_ok = [EvaluationSample(f"T{i:02d}", passed=True, score=4.0) for i in range(25)]
        cross_ok = [EvaluationSample(f"T{i:02d}", passed=(i != 0), score=4.0 if i != 0 else 3.0) for i in range(25)]
        ok_report = compute_self_enhancement_bias(self_ok, cross_ok, max_gap_pct=5.0)
        assert ok_report["pass_rate_gap_pct"] == pytest.approx(4.0, abs=1e-4)
        assert ok_report["agreement_gap_pct"] == pytest.approx(4.0, abs=1e-4)
        assert ok_report["within_threshold"] is True

        # 20 tasks where self-judge inflates 4 failing answers -> 20% gap (>= 5%)
        self_biased = [EvaluationSample(f"T{i:02d}", passed=True, score=5.0) for i in range(20)]
        cross_strict = [EvaluationSample(f"T{i:02d}", passed=(i >= 4), score=5.0 if i >= 4 else 2.0) for i in range(20)]
        biased_report = compute_self_enhancement_bias(self_biased, cross_strict, max_gap_pct=5.0)
        assert biased_report["pass_rate_gap_pct"] == pytest.approx(20.0, abs=1e-4)
        assert biased_report["mean_score_bias"] > 0
        assert biased_report["within_threshold"] is False

    def test_bias_rejects_mismatched_or_empty_samples(self):
        with pytest.raises(ValueError):
            compute_self_enhancement_bias([], [])
        with pytest.raises(ValueError):
            compute_self_enhancement_bias(
                [EvaluationSample("T01", True, 5.0)],
                [EvaluationSample("T02", True, 5.0)],
            )


class TestBenchmarkOrchestratorOffline:
    def test_benchmark_runner_and_bias_pipeline_over_20_tasks(self):
        model_a = ConstantAnswerChatModel()
        model_b = ConstantAnswerChatModel(
            judge_reply=(
                "SCORE: 4\n"
                "EXPLANATION: Good response.\n"
                "INTENT_DETECTED: YES\n"
                "INTENT_RESOLVED: YES\n"
                "USER_INTENT: Answer task\n"
                "AGENT_INTENT: Answer task\n"
            )
        )

        # Direct QA subset gets 100% task_success when no tools expected
        qa_tasks = [t for t in BENCHMARK_TASKS if t.category == "general_qa"]
        summary = run_single_model_benchmark(
            "model-a",
            agent_llm=model_a,
            judge_llm=model_b,
            judge_name="model-b",
            tasks=qa_tasks,
        )
        assert summary["task_count"] == 4
        assert summary["intent_pass_rate"] == 1.0
        assert summary["task_success_rate"] == 1.0

        # Full 20-task benchmark execution check
        full_summary = run_single_model_benchmark(
            "model-a",
            agent_llm=model_a,
            judge_llm=model_b,
            tasks=BENCHMARK_TASKS,
        )
        assert full_summary["task_count"] == 20
        assert len(full_summary["records"]) == 20
        assert full_summary["intent_pass_rate"] == 1.0

        bias = evaluate_cross_model_and_self_bias(
            agent_model_name="model-a",
            agent_llm=model_a,
            cross_judge_name="model-b",
            cross_judge_llm=model_b,
            tasks=qa_tasks,
        )
        assert bias["agreement_gap_pct"] == 0.0
        assert bias["within_threshold"] is True

        rel = validate_judge_against_human_labels(summary["records"], [True, True, True, True])
        assert rel["percent_agreement"] == 100.0
        assert rel["cohens_kappa"] == 1.0

    def test_multi_backup_cooldown_failover(self):
        from essay_agent.llm.llm_proxy import FallbackChatModel

        class RateLimitedModel(BaseChatModel):
            model_name: str
            calls: int = 0

            @property
            def _llm_type(self) -> str:
                return "rate-limited"

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                self.calls += 1
                raise RuntimeError(f"429 RESOURCE_EXHAUSTED for {self.model_name}")

        m1 = RateLimitedModel(model_name="primary-429")
        m2 = RateLimitedModel(model_name="backup1-429")
        m3 = ConstantAnswerChatModel(answer_text="Backup2 succeeded")
        fb = FallbackChatModel(primary=m1, backups=[m2, m3], cooldown_seconds=60.0)

        first = fb.invoke("hi")
        second = fb.invoke("hello again")
        assert first.content == "Backup2 succeeded"
        assert second.content == "Backup2 succeeded"
        # First call tried m1 & m2 once; second call skipped straight to m3 due to per-model cooldown
        assert m1.calls == 1
        assert m2.calls == 1

    def test_bias_evaluator_excludes_error_judge_calls_from_bias_score(self):
        class FlakyCrossJudge(BaseChatModel):
            calls: int = 0

            @property
            def _llm_type(self):
                return "flaky-judge"

            def with_structured_output(self, schema, **kwargs):
                raise NotImplementedError

            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("429 RESOURCE_EXHAUSTED")
                return ChatResult(
                    generations=[
                        ChatGeneration(
                            message=AIMessage(
                                content=(
                                    "SCORE: 5\nEXPLANATION: Ok.\nINTENT_DETECTED: YES\n"
                                    "INTENT_RESOLVED: YES\nUSER_INTENT: QA\nAGENT_INTENT: QA\n"
                                )
                            )
                        )
                    ]
                )

        qa_tasks = BENCHMARK_TASKS[:2]
        report = evaluate_cross_model_and_self_bias(
            agent_model_name="m-a",
            agent_llm=ConstantAnswerChatModel(),
            cross_judge_name="m-b",
            cross_judge_llm=FlakyCrossJudge(),
            tasks=qa_tasks,
            parallel=False,  # the flaky judge fails on its first call, so the call order must be fixed
        )
        assert report["n"] == 1
        assert report["error_count"] == 1
        assert report["error_task_ids"] == ["T01"]
        assert report["agreement_gap_pct"] == 0.0


@pytest.mark.integration
class TestBenchmarkMetricsLive:
    def test_live_cross_model_vs_self_judging_on_accessible_gemini_models(self):
        from essay_agent.llm.llm_proxy import setup_llm

        lite_llm = setup_llm(primary_model="google_genai:gemini-3.5-flash-lite", backup_models=[])
        flash36_llm = setup_llm(primary_model="google_genai:gemini-3.6-flash", backup_models=[])

        qa_tasks = BENCHMARK_TASKS[:3]
        bias = evaluate_cross_model_and_self_bias(
            agent_model_name="gemini-3.5-flash-lite",
            agent_llm=lite_llm,
            cross_judge_name="gemini-3.6-flash",
            cross_judge_llm=flash36_llm,
            tasks=qa_tasks,
        )
        assert bias["n"] >= 1
        assert bias["error_count"] == 0
        assert 0.0 <= bias["agreement_gap_pct"] <= 100.0
        print("LIVE SELF-VS-CROSS BIAS REPORT:", bias)
