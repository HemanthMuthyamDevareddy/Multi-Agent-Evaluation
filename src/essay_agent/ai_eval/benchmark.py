"""Benchmark pipeline in two separate phases.

Phase 1 (`run_agent_tasks`): run the agent once per task, check the trajectory (no LLM), and save every
run to JSON. Phase 2 (`judge_run_records`): score saved runs with one or more judges. Re-judging, the
cross-judge and human labelling read the saved runs, so the agent is never re-run just to judge again.

Every record carries LLM call and token counts (`usage`) for the agent phase and for each judge.
"""

import contextvars
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from essay_agent.ai_eval._intent_resolution import IntentResolutionEvaluator
from essay_agent.ai_eval.metrics import (
    EvaluationSample,
    compute_judge_reliability,
    compute_self_enhancement_bias,
    compute_task_success,
)
from essay_agent.ai_eval.tasks import (
    BENCHMARK_TASKS,
    BenchmarkTask,
    build_reference_trajectory,
    describe_expected_behavior,
)
from essay_agent.configs.app_config import settings
from essay_agent.graph.evaluation import evaluate_tool_usage
from essay_agent.graph.multi_agent_graph import create_multi_agent_graph
from essay_agent.graph.run_graph import run_multi_agent_workflow
from essay_agent.llm.llm_proxy import setup_llm
from essay_agent.llm.usage import merge_usage, track_usage

logger = logging.getLogger(__name__)


def _resolve_model(model_or_name: Any) -> Any:
    if isinstance(model_or_name, str):
        return setup_llm(primary_model=model_or_name, backup_models=[])
    return model_or_name


# --- saving and loading runs ---------------------------------------------------------------


def _record_path(runs_dir: Path, task_id: str) -> Path:
    return Path(runs_dir) / f"{task_id}.json"


def save_run_record(record: dict[str, Any], runs_dir: Path) -> Path:
    """Write one task record as JSON (atomic replace, so a crash never leaves half a file)."""
    path = _record_path(runs_dir, record["task_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)
    return path


def load_run_records(runs_dir: Path, task_ids: Optional[Sequence[str]] = None) -> list[dict[str, Any]]:
    """Load saved task records, sorted by task_id (optionally only the given task_ids)."""
    wanted = set(task_ids) if task_ids is not None else None
    records = []
    for path in sorted(Path(runs_dir).glob("*.json")):
        if path.name.startswith("summary"):
            continue
        record = json.loads(path.read_text(encoding="utf-8"))
        if "task_id" in record and (wanted is None or record["task_id"] in wanted):
            records.append(record)
    return records


# --- phase 1: run the agent ------------------------------------------------------------------


def _default_workers(key: str) -> int:
    return max(1, int(settings.get(f"benchmark.{key}", 1)))


def _run_in_pool(fn: Callable[[Any], Any], items: Sequence[Any], workers: int) -> list[Any]:
    """Run fn over items with up to `workers` threads; results keep the input order.

    Safe for provider rate limits: every NVIDIA request, from any thread, waits for a slot in the
    shared throttle (llm.nvidia_min_interval_seconds apart), so more workers never raise the
    request rate above the limit. They only fill the time one task spends waiting for a reply.
    """
    if workers <= 1 or len(items) <= 1:
        return [fn(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, fn, item) for item in items]
        return [f.result() for f in futures]


def run_agent_tasks(
    agent_llm: Any,
    *,
    model_name: str = "",
    tasks: Sequence[BenchmarkTask] = BENCHMARK_TASKS,
    graph_factory: Optional[Callable[[Any], Any]] = None,
    task_delay_seconds: float = 0.0,
    runs_dir: Optional[Path] = None,
    skip_existing: bool = False,
    workers: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Run the agent once per task, check its trajectory, and (if runs_dir is set) save each record.

    skip_existing=True reuses records already in runs_dir, so an interrupted run can resume
    without repeating the tasks that finished. workers > 1 runs that many tasks at the same time
    (default: benchmark.agent_workers); task_delay_seconds applies only when workers == 1.
    """
    resolved_agent_llm = _resolve_model(agent_llm)
    graph = (graph_factory or create_multi_agent_graph)(resolved_agent_llm)
    workers = workers if workers is not None else _default_workers("agent_workers")

    existing: dict[str, dict[str, Any]] = {}
    if runs_dir is not None and skip_existing and Path(runs_dir).exists():
        existing = {r["task_id"]: r for r in load_run_records(runs_dir) if not r.get("error")}

    first_run = [True]

    def run_one(task: BenchmarkTask) -> dict[str, Any]:
        if task.task_id in existing:
            logger.info("[%s] reusing saved run", task.task_id)
            return existing[task.task_id]
        if workers <= 1 and task_delay_seconds > 0 and not first_run[0]:
            time.sleep(task_delay_seconds)
        first_run[0] = False
        return _run_agent_task(graph, task, model_name, runs_dir)

    return _run_in_pool(run_one, list(tasks), workers)


def _run_agent_task(graph: Any, task: BenchmarkTask, model_name: str, runs_dir: Optional[Path]) -> dict[str, Any]:
    """Run one task through the graph, check its trajectory, save it, and return the record."""
    record: dict[str, Any] = {
        "task_id": task.task_id,
        "category": task.category,
        "prompt": task.prompt,
        "agent_model": model_name,
        "final_response": "",
        "openai_messages": [],
        "trajectory_results": {},
        "judgments": {},
    }
    started = time.monotonic()
    with track_usage(label=f"{task.task_id} agent") as usage:
        try:
            run_res = run_multi_agent_workflow(task.prompt, graph=graph)
            record["final_response"] = run_res["final_response"]
            record["openai_messages"] = run_res["openai_messages"]
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
            logger.warning("[%s] agent run failed: %s", task.task_id, record["error"])
    record["duration_seconds"] = round(time.monotonic() - started, 2)
    record["usage"] = {"agent": usage.snapshot(), "judges": {}}

    if "error" not in record:
        # Trajectory matching is deterministic (no LLM calls).
        _, traj_results = evaluate_tool_usage(
            task.prompt,
            reference_outputs=build_reference_trajectory(task),
            outputs=record["openai_messages"],
        )
        record["trajectory_results"] = traj_results

    if runs_dir is not None:
        save_run_record(record, runs_dir)
    return record


# --- phase 2: judge saved runs ---------------------------------------------------------------


def _judge_one(
    evaluator: IntentResolutionEvaluator, record: dict[str, Any], task: Optional[BenchmarkTask], label: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    with track_usage(label=label) as usage:
        result = evaluator(
            query=record["prompt"],
            response=record.get("final_response") or "No response generated",
            tool_calls=record.get("openai_messages") or [],
            expected_behavior=describe_expected_behavior(task) if task is not None else None,
        )
    judgment = {
        "score": float(result.get("intent_resolution", 0.0)),
        "result": str(result.get("intent_resolution_result", "error")),
        "reason": result.get("intent_resolution_reason", ""),
        "checks": result.get("checks", {}),
        "raw_score": (result.get("additional_details", {}).get("parsed_details", {}) or {}).get("judge_raw_score"),
    }
    return judgment, usage.snapshot()


def judge_run_records(
    records: Sequence[dict[str, Any]],
    judges: Mapping[str, Any],
    *,
    tasks: Sequence[BenchmarkTask] = BENCHMARK_TASKS,
    threshold: float = 3.0,
    parallel: Optional[bool] = None,
    runs_dir: Optional[Path] = None,
    task_delay_seconds: float = 0.0,
    workers: Optional[int] = None,
    only_failed: bool = False,
) -> list[dict[str, Any]]:
    """Score each saved run with every judge and store results under record['judgments'][judge_name].

    only_failed=True judges only (task, judge) pairs with no verdict yet or an "error" verdict,
    so a retry pass after provider failures does not repeat successful judge calls.

    Every (task, judge) pair is one job. parallel=True runs up to `workers` jobs at the same time
    (default: benchmark.judge_workers); parallel=False runs them one by one. Parallel jobs never break
    the provider rate limit: all NVIDIA models share one throttle (llm.nvidia_min_interval_seconds)
    and the 429 backoff, whatever thread they run in. task_delay_seconds applies only when sequential.
    """
    if parallel is None:
        parallel = bool(settings.get("evaluation.parallel_judges", True))
    if workers is None:
        workers = max(_default_workers("judge_workers"), len(judges))
    if not parallel:
        workers = 1
    task_by_id = {t.task_id: t for t in tasks}
    evaluators = {
        name: IntentResolutionEvaluator(threshold=threshold, llm=_resolve_model(llm)) for name, llm in judges.items()
    }

    jobs: list[tuple[dict[str, Any], str]] = []
    for record in records:
        record.setdefault("judgments", {})
        record.setdefault("usage", {}).setdefault("judges", {})
        if record.get("error"):
            for name in evaluators:
                record["judgments"][name] = {"score": 0.0, "result": "error", "reason": "agent run failed", "checks": {}}
            continue
        jobs.extend(
            (record, name)
            for name in evaluators
            if not only_failed or record["judgments"].get(name, {}).get("result", "error") == "error"
        )

    save_lock = threading.Lock()
    first_job = [True]

    def judge_job(job: tuple[dict[str, Any], str]) -> None:
        record, name = job
        if workers <= 1 and task_delay_seconds > 0 and not first_job[0]:
            time.sleep(task_delay_seconds)
        first_job[0] = False
        judgment, usage = _judge_one(
            evaluators[name], record, task_by_id.get(record["task_id"]), f"{record['task_id']} judge={name}"
        )
        with save_lock:  # one writer per file at a time; save after each job so a crash keeps finished work
            record["judgments"][name] = judgment
            record["usage"]["judges"][name] = usage
            if runs_dir is not None:
                save_run_record(record, runs_dir)

    _run_in_pool(judge_job, jobs, workers)
    return list(records)


# --- summaries -------------------------------------------------------------------------------


def summarize_usage(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Total LLM calls and tokens: agent phase, each judge, and per task."""
    agent = merge_usage([r.get("usage", {}).get("agent", {}) for r in records])
    judge_names = sorted({name for r in records for name in r.get("usage", {}).get("judges", {})})
    judges = {
        name: merge_usage([r.get("usage", {}).get("judges", {}).get(name, {}) for r in records])
        for name in judge_names
    }
    per_task = {
        r["task_id"]: {
            "agent_calls": r.get("usage", {}).get("agent", {}).get("calls", 0),
            "agent_tokens": r.get("usage", {}).get("agent", {}).get("total_tokens", 0),
            "agent_retries": r.get("usage", {}).get("agent", {}).get("retries", 0),
            "judge_calls": sum(j.get("calls", 0) for j in r.get("usage", {}).get("judges", {}).values()),
        }
        for r in records
    }
    total = merge_usage([agent, *judges.values()])
    return {"total": total, "agent": agent, "judges": judges, "per_task": per_task}


def _score_records(records: Sequence[dict[str, Any]], judge_name: str, threshold: float) -> list[dict[str, Any]]:
    """Flatten one judge's verdicts into the per-task record format used by the summaries."""
    scored = []
    for r in records:
        judgment = r.get("judgments", {}).get(judge_name, {"score": 0.0, "result": "error"})
        score = float(judgment.get("score", 0.0))
        label = str(judgment.get("result", "error"))
        if r.get("error"):
            success = {"intent_passed": False, "trajectory_passed": False, "task_success": False}
        else:
            success = compute_task_success(
                intent_score=score,
                intent_threshold=threshold,
                intent_result=label,
                final_response=r.get("final_response", ""),
                trajectory_results=r.get("trajectory_results"),
            )
        item = {
            "task_id": r["task_id"],
            "category": r.get("category"),
            "prompt": r.get("prompt"),
            "final_response": r.get("final_response", ""),
            "openai_messages": r.get("openai_messages", []),
            "intent_score": score,
            "intent_result": label,
            "intent_checks": judgment.get("checks", {}),
            "intent_passed": success["intent_passed"],
            "trajectory_passed": success["trajectory_passed"],
            "task_success": success["task_success"],
            "usage": r.get("usage", {}),
        }
        if r.get("error"):
            item["error"] = r["error"]
        scored.append(item)
    return scored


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
    runs_dir: Optional[Path] = None,
    records: Optional[Sequence[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Run a single agent model over benchmark tasks and score with a specified judge.

    Pass `records` (e.g. from load_run_records) to judge saved runs without running the agent again.
    """
    resolved_agent_llm = None
    if records is None:
        resolved_agent_llm = _resolve_model(agent_llm if agent_llm is not None else model_name)
        records = run_agent_tasks(
            resolved_agent_llm,
            model_name=model_name,
            tasks=tasks,
            graph_factory=graph_factory,
            task_delay_seconds=task_delay_seconds,
            runs_dir=runs_dir,
        )
    if judge_llm is None:
        judge_llm = resolved_agent_llm if resolved_agent_llm is not None else _resolve_model(model_name)
    name = judge_name or model_name
    judge_run_records(records, {name: judge_llm}, tasks=tasks, threshold=threshold, runs_dir=runs_dir)

    task_records = _score_records(records, name, threshold)
    n = len(task_records)
    return {
        "agent_model": model_name,
        "judge_model": name,
        "task_count": n,
        "mean_intent_score": round(sum(r["intent_score"] for r in task_records) / n, 4) if n else 0.0,
        "intent_pass_rate": round(sum(1 for r in task_records if r["intent_passed"]) / n, 4) if n else 0.0,
        "task_success_rate": round(sum(1 for r in task_records if r["task_success"]) / n, 4) if n else 0.0,
        "usage": summarize_usage(records),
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
    runs_dir: Optional[Path] = None,
    records: Optional[Sequence[dict[str, Any]]] = None,
    parallel: Optional[bool] = None,
) -> dict[str, Any]:
    """Run an agent once per task, then score with both self-judge and cross-judge to measure bias.

    Pass `records` to reuse saved runs: then the agent is not run again and only the two judges are called.
    """
    resolved_agent_llm = _resolve_model(agent_llm)
    if records is None:
        records = run_agent_tasks(
            resolved_agent_llm,
            model_name=agent_model_name,
            tasks=tasks,
            graph_factory=graph_factory,
            task_delay_seconds=task_delay_seconds,
            runs_dir=runs_dir,
        )

    self_key, cross_key = f"self:{agent_model_name}", f"cross:{cross_judge_name}"
    judge_run_records(
        records,
        {self_key: resolved_agent_llm, cross_key: _resolve_model(cross_judge_llm)},
        tasks=tasks,
        threshold=threshold,
        parallel=parallel,
        runs_dir=runs_dir,
    )

    self_samples: list[EvaluationSample] = []
    cross_samples: list[EvaluationSample] = []
    error_task_ids: list[str] = []
    for record in records:
        self_res = record["judgments"].get(self_key, {})
        cross_res = record["judgments"].get(cross_key, {})
        if self_res.get("result", "error") == "error" or cross_res.get("result", "error") == "error":
            error_task_ids.append(record["task_id"])
            continue
        self_samples.append(
            EvaluationSample(task_id=record["task_id"], passed=self_res["result"] == "pass", score=float(self_res["score"]))
        )
        cross_samples.append(
            EvaluationSample(task_id=record["task_id"], passed=cross_res["result"] == "pass", score=float(cross_res["score"]))
        )

    usage = summarize_usage(records)
    if not self_samples:
        return {
            "n": 0,
            "error_count": len(error_task_ids),
            "error_task_ids": error_task_ids,
            "within_threshold": False,
            "agent_model": agent_model_name,
            "cross_judge_model": cross_judge_name,
            "usage": usage,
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
    bias_report["usage"] = usage
    return bias_report


def validate_judge_against_human_labels(
    judge_records: Sequence[dict[str, Any]],
    human_labels: Sequence[bool],
) -> dict[str, Any]:
    """Validate IntentResolutionEvaluator pass/fail predictions against human ground-truth labels."""
    judge_labels = [bool(r.get("intent_passed", r.get("intent_result") == "pass")) for r in judge_records]
    return compute_judge_reliability(human_labels=human_labels, judge_labels=judge_labels)
