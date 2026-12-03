import time
from typing import Any, Callable, Optional, Sequence

from essay_agent.ai_eval._intent_resolution import IntentResolutionEvaluator
from essay_agent.ai_eval.metrics import (
    EvaluationSample,
    compute_judge_reliability,
    compute_self_enhancement_bias,
    compute_task_success,
)
from essay_agent.ai_eval.tasks import BENCHMARK_TASKS, BenchmarkTask, build_reference_trajectory
from essay_agent.graph.evaluation import evaluate_tool_usage
from essay_agent.graph.multi_agent_graph import create_multi_agent_graph
from essay_agent.graph.run_graph import run_multi_agent_workflow
from essay_agent.llm.llm_proxy import setup_llm


def _resolve_model(model_or_name: Any) -> Any:
    if isinstance(model_or_name, str):
        return setup_llm(primary_model=model_or_name, backup_models=[])
    return model_or_name


def run_single_model_benchmark(
    model_name: str,
    *,
    agent_llm: Any = None,
    judge_llm: Any = None,
    judge_name: Optional[str] = None,
    tasks: Sequence[BenchmarkTask] = BENCHMARK_TASKS,
    threshold: float = 3.0,
    graph_factory: Optional[Callable[[Any], Any]] = None,
    task_delay_seconds: float = 0.0,
) -> dict[str, Any]:
    """Run a single agent model over benchmark tasks and score with a specified judge."""
    resolved_agent_llm = _resolve_model(agent_llm if agent_llm is not None else model_name)
    resolved_judge_llm = _resolve_model(judge_llm if judge_llm is not None else resolved_agent_llm)

    graph = (graph_factory or create_multi_agent_graph)(resolved_agent_llm)
    evaluator = IntentResolutionEvaluator(threshold=threshold, llm=resolved_judge_llm)

    task_records: list[dict[str, Any]] = []
    intent_scores: list[float] = []
    success_count = 0

    for idx, task in enumerate(tasks):
        if idx > 0 and task_delay_seconds > 0:
            time.sleep(task_delay_seconds)
        try:
            run_res = run_multi_agent_workflow(task.prompt, graph=graph)
            ref_traj = build_reference_trajectory(task)
            _, traj_results = evaluate_tool_usage(
                task.prompt,
                reference_outputs=ref_traj,
                outputs=run_res["openai_messages"],
            )
            intent_res = evaluator(
                query=task.prompt,
                response=run_res["final_response"] or "No response generated",
                tool_calls=run_res["openai_messages"],
            )
            score = float(intent_res.get("intent_resolution", 0.0))
            result_label = str(intent_res.get("intent_resolution_result", "error"))
            success_info = compute_task_success(
                intent_score=score,
                intent_threshold=threshold,
                intent_result=result_label,
                final_response=run_res["final_response"],
                trajectory_results=traj_results,
            )
            error_msg = None
            final_response = run_res["final_response"]
            openai_messages = run_res["openai_messages"]
        except Exception as exc:
            score = 0.0
            result_label = "error"
            success_info = {
                "intent_passed": False,
                "trajectory_passed": False,
                "task_success": False,
            }
            error_msg = str(exc)
            final_response = ""
            openai_messages = []

        intent_scores.append(score)
        if success_info["task_success"]:
            success_count += 1

        record = {
            "task_id": task.task_id,
            "category": task.category,
            "prompt": task.prompt,
            "final_response": final_response,
            "openai_messages": openai_messages,
            "intent_score": score,
            "intent_result": result_label,
            "intent_passed": success_info["intent_passed"],
            "trajectory_passed": success_info["trajectory_passed"],
            "task_success": success_info["task_success"],
        }
        if error_msg is not None:
            record["error"] = error_msg
        task_records.append(record)

    n = len(tasks)
    return {
        "agent_model": model_name,
        "judge_model": judge_name or model_name,
        "task_count": n,
        "mean_intent_score": round(sum(intent_scores) / n, 4) if n else 0.0,
        "intent_pass_rate": round(sum(1 for r in task_records if r["intent_passed"]) / n, 4) if n else 0.0,
        "task_success_rate": round(success_count / n, 4) if n else 0.0,
        "records": task_records,
    }


def evaluate_cross_model_and_self_bias(
    *,
    agent_model_name: str,
    agent_llm: Any,
    cross_judge_name: str,
    cross_judge_llm: Any,
    tasks: Sequence[BenchmarkTask] = BENCHMARK_TASKS,
    threshold: float = 3.0,
    max_gap_pct: float = 5.0,
    graph_factory: Optional[Callable[[Any], Any]] = None,
    task_delay_seconds: float = 0.0,
) -> dict[str, Any]:
    """Run an agent once per task, then score with both self-judge and cross-judge to measure bias."""
    resolved_agent_llm = _resolve_model(agent_llm)
    resolved_cross_llm = _resolve_model(cross_judge_llm)

    graph = (graph_factory or create_multi_agent_graph)(resolved_agent_llm)
    self_judge = IntentResolutionEvaluator(threshold=threshold, llm=resolved_agent_llm)
    cross_judge = IntentResolutionEvaluator(threshold=threshold, llm=resolved_cross_llm)

    self_samples: list[EvaluationSample] = []
    cross_samples: list[EvaluationSample] = []
    error_task_ids: list[str] = []

    for idx, task in enumerate(tasks):
        if idx > 0 and task_delay_seconds > 0:
            time.sleep(task_delay_seconds)
        run_res = run_multi_agent_workflow(task.prompt, graph=graph)
        response = run_res["final_response"] or "No response generated"
        tool_calls = run_res["openai_messages"]

        self_res = self_judge(query=task.prompt, response=response, tool_calls=tool_calls)
        cross_res = cross_judge(query=task.prompt, response=response, tool_calls=tool_calls)

        if self_res.get("intent_resolution_result") == "error" or cross_res.get("intent_resolution_result") == "error":
            error_task_ids.append(task.task_id)
            continue

        self_samples.append(
            EvaluationSample(
                task_id=task.task_id,
                passed=self_res.get("intent_resolution_result") == "pass",
                score=float(self_res.get("intent_resolution", 0.0)),
            )
        )
        cross_samples.append(
            EvaluationSample(
                task_id=task.task_id,
                passed=cross_res.get("intent_resolution_result") == "pass",
                score=float(cross_res.get("intent_resolution", 0.0)),
            )
        )

    if not self_samples:
        return {
            "n": 0,
            "error_count": len(error_task_ids),
            "error_task_ids": error_task_ids,
            "within_threshold": False,
            "agent_model": agent_model_name,
            "cross_judge_model": cross_judge_name,
        }

    bias_report = compute_self_enhancement_bias(
        self_samples,
        cross_samples,
        max_gap_pct=max_gap_pct,
    )
    bias_report["error_count"] = len(error_task_ids)
    bias_report["error_task_ids"] = error_task_ids
    bias_report["agent_model"] = agent_model_name
    bias_report["cross_judge_model"] = cross_judge_name
    return bias_report


def validate_judge_against_human_labels(
    judge_records: Sequence[dict[str, Any]],
    human_labels: Sequence[bool],
) -> dict[str, Any]:
    """Validate IntentResolutionEvaluator pass/fail predictions against human ground-truth labels."""
    judge_labels = [bool(r.get("intent_passed", r.get("intent_result") == "pass")) for r in judge_records]
    return compute_judge_reliability(human_labels=human_labels, judge_labels=judge_labels)
