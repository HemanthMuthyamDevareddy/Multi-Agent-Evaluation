"""Command-line benchmark runner.

    # Phase 1 + 2: run the agent on all tasks, save runs, judge them (strong judge + self-judge in parallel)
    uv run python -m essay_agent.ai_eval.run_benchmark run

    # Resume an interrupted run (tasks already saved are not run again)
    uv run python -m essay_agent.ai_eval.run_benchmark run --out runs/20261207-1200 --resume

    # Phase 2 only: judge saved runs again (no agent calls), e.g. with another judge
    uv run python -m essay_agent.ai_eval.run_benchmark judge --runs runs/20261207-1200 --judge nvidia:moonshotai/kimi-k3.1-pro

Models default to the `benchmark` section of settings.yaml. Results go to <out>/T*.json (one file per
task) and <out>/summary.json (metrics, self-enhancement bias, LLM calls and tokens).
"""

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Optional

from essay_agent.ai_eval.benchmark import (
    _score_records,
    judge_run_records,
    load_run_records,
    run_agent_tasks,
    summarize_usage,
)
from essay_agent.ai_eval.metrics import EvaluationSample, compute_self_enhancement_bias
from essay_agent.ai_eval.tasks import ALL_TASKS, BENCHMARK_TASKS, HARD_TASKS
from essay_agent.configs.app_config import PROJECT_ROOT, settings
from essay_agent.llm.llm_proxy import setup_llm, throttle_stats

logger = logging.getLogger(__name__)


def _setting(name: str, override: Optional[str]) -> str:
    value = override or str(settings.get(f"benchmark.{name}", "") or "")
    if not value:
        sys.exit(f"No {name} given. Pass --{name.replace('_model', '')} or set benchmark.{name} in settings.yaml.")
    return value


def _select_tasks(task_ids: Optional[str]):
    """None or 'core': the 20 core tasks. 'hard': T21-T40. 'all': all 40. Otherwise comma-separated ids."""
    named = {"core": BENCHMARK_TASKS, "hard": HARD_TASKS, "all": ALL_TASKS}
    if not task_ids:
        return list(BENCHMARK_TASKS)
    if task_ids.strip().lower() in named:
        return list(named[task_ids.strip().lower()])
    wanted = {t.strip() for t in task_ids.split(",") if t.strip()}
    return [t for t in ALL_TASKS if t.task_id in wanted]


def _bias(records: list[dict[str, Any]], self_key: str, judge_key: str) -> dict[str, Any]:
    self_s, cross_s, errors = [], [], []
    for r in records:
        s, c = r.get("judgments", {}).get(self_key, {}), r.get("judgments", {}).get(judge_key, {})
        if s.get("result", "error") == "error" or c.get("result", "error") == "error":
            errors.append(r["task_id"])
            continue
        self_s.append(EvaluationSample(r["task_id"], s["result"] == "pass", float(s["score"])))
        cross_s.append(EvaluationSample(r["task_id"], c["result"] == "pass", float(c["score"])))
    if not self_s:
        return {"n": 0, "error_task_ids": errors}
    report = compute_self_enhancement_bias(self_s, cross_s)
    report["error_task_ids"] = errors
    return report


def _summary(records: list[dict[str, Any]], judge_key: str, self_key: Optional[str], threshold: float) -> dict[str, Any]:
    scored = _score_records(records, judge_key, threshold)
    n = len(scored)
    by_category: dict[str, list[int]] = {}
    for r in scored:
        counts = by_category.setdefault(r["category"], [0, 0])
        counts[0] += int(r["task_success"])
        counts[1] += 1
    summary = {
        "judge": judge_key,
        "task_count": n,
        "task_success_rate": round(sum(r["task_success"] for r in scored) / n, 4) if n else 0.0,
        "intent_pass_rate": round(sum(r["intent_passed"] for r in scored) / n, 4) if n else 0.0,
        "trajectory_pass_rate": round(sum(bool(r["trajectory_passed"]) for r in scored) / n, 4) if n else 0.0,
        "mean_intent_score": round(sum(r["intent_score"] for r in scored) / n, 4) if n else 0.0,
        "by_category": {k: f"{v[0]}/{v[1]}" for k, v in sorted(by_category.items())},
        "failed_tasks": [
            {"task_id": r["task_id"], "intent_score": r["intent_score"], "trajectory_passed": r["trajectory_passed"],
             "checks": r["intent_checks"], "error": r.get("error")}
            for r in scored if not r["task_success"]
        ],
        "usage": summarize_usage(records),
    }
    if self_key:
        summary["self_enhancement_bias"] = _bias(records, self_key, judge_key)
    return summary


def _print_usage(usage: dict[str, Any]) -> None:
    print("\nLLM usage (calls / retries / input tokens / output tokens):")
    rows = [("agent", usage["agent"]), *[(f"judge {k}", v) for k, v in usage["judges"].items()], ("TOTAL", usage["total"])]
    for name, u in rows:
        print(f"  {name:<50} {u['calls']:>5} / {u['retries']:>3} / {u['input_tokens']:>9} / {u['output_tokens']:>8}")
    print("\nPer task (agent calls, agent tokens, rate-limit retries, judge calls):")
    for task_id, t in usage["per_task"].items():
        print(f"  {task_id}: {t['agent_calls']:>3} calls  {t['agent_tokens']:>8} tokens  "
              f"{t['agent_retries']:>2} retries  {t['judge_calls']:>2} judge calls")


def _judge_and_summarize(records, runs_dir: Path, judge_name: str, self_name: Optional[str], args) -> None:
    judges = {f"judge:{judge_name}": setup_llm(primary_model=judge_name, backup_models=[])}
    if self_name:
        judges[f"self:{self_name}"] = setup_llm(primary_model=self_name, backup_models=[])
    judge_run_records(
        records, judges, tasks=ALL_TASKS, threshold=args.threshold,
        runs_dir=runs_dir, task_delay_seconds=args.delay, workers=args.workers,
    )
    # Retry passes: judge calls that still failed after the proxy's own retries (429/5xx/timeouts)
    # are sent again, only those, through the same shared rate limiter.
    for attempt in range(1, args.retry_passes + 1):
        failed = [
            (r["task_id"], name) for r in records if not r.get("error")
            for name in judges if r.get("judgments", {}).get(name, {}).get("result", "error") == "error"
        ]
        if not failed:
            break
        logger.warning("Judge retry pass %d/%d for %d failed judge calls: %s (waiting %ss first)",
                       attempt, args.retry_passes, len(failed), failed, args.retry_wait)
        time.sleep(args.retry_wait)
        judge_run_records(
            records, judges, tasks=ALL_TASKS, threshold=args.threshold,
            runs_dir=runs_dir, workers=args.workers, only_failed=True,
        )
    summary = _summary(records, f"judge:{judge_name}", f"self:{self_name}" if self_name else None, args.threshold)
    summary["wall_seconds"] = round(time.monotonic() - args.started, 1)
    summary["nvidia_rate"] = throttle_stats("nvidia")
    (runs_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"\nTask success rate: {summary['task_success_rate']}  (judge: {judge_name})")
    print(f"Intent pass rate:  {summary['intent_pass_rate']}   Trajectory pass rate: {summary['trajectory_pass_rate']}")
    print(f"By category: {summary['by_category']}")
    if "self_enhancement_bias" in summary:
        b = summary["self_enhancement_bias"]
        print(f"Self-enhancement bias: pass-rate gap {b.get('pass_rate_gap_pct')}%, "
              f"agreement gap {b.get('agreement_gap_pct')}%, mean score bias {b.get('mean_score_bias')}")
    _print_usage(summary["usage"])
    rate = summary["nvidia_rate"]
    print(f"\nNVIDIA requests: {rate['requests']} in {summary['wall_seconds']}s; most started in any 60s window: {rate['peak_per_60s']} (limit 40)")
    print(f"\nSaved: {runs_dir / 'summary.json'}")


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Run and judge the multi-agent benchmark.")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run the agent on the tasks, save runs, then judge them.")
    run_p.add_argument("--agent", help="Agent model, e.g. nvidia:<model>. Default: benchmark.agent_model")
    run_p.add_argument("--judge", help="Judge model. Default: benchmark.judge_model")
    run_p.add_argument("--out", help="Output folder. Default: runs/<timestamp>")
    run_p.add_argument("--resume", action="store_true", help="Reuse tasks already saved in --out.")
    run_p.add_argument("--no-self-judge", action="store_true", help="Skip the self-judge (no bias report, fewer calls).")

    judge_p = sub.add_parser("judge", help="Judge saved runs again. Makes no agent calls.")
    judge_p.add_argument("--runs", required=True, help="Folder with saved T*.json runs.")
    judge_p.add_argument("--judge", help="Judge model. Default: benchmark.judge_model")
    judge_p.add_argument("--self-judge", help="Also judge with this model (normally the agent model) for the bias report.")

    for p in (run_p, judge_p):
        p.add_argument("--tasks", help="core (T01-T20, default), hard (T21-T40), all, or comma-separated ids e.g. T01,T25.")
        p.add_argument("--threshold", type=float, default=float(settings.get("evaluation.intent_threshold", 3)))
        p.add_argument("--delay", type=float, default=float(settings.get("benchmark.task_delay_seconds", 0)),
                       help="Seconds to wait between tasks (helps with provider rate limits).")
        p.add_argument("--workers", type=int, default=None,
                       help="Tasks run at the same time. Default: benchmark.agent_workers / judge_workers. Rate stays under the throttle.")
        p.add_argument("--retry-passes", type=int, default=int(settings.get("benchmark.retry_passes", 2)),
                       help="Extra passes that re-send only failed tasks / judge calls.")
        p.add_argument("--retry-wait", type=float, default=float(settings.get("benchmark.retry_wait_seconds", 60)),
                       help="Seconds to wait before each retry pass (lets provider overload clear).")

    args = parser.parse_args(argv)
    args.started = time.monotonic()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    tasks = _select_tasks(args.tasks)

    if args.command == "run":
        agent_name = _setting("agent_model", args.agent)
        judge_name = _setting("judge_model", args.judge)
        runs_dir = Path(args.out) if args.out else PROJECT_ROOT / "runs" / time.strftime("%Y%m%d-%H%M%S")
        print(f"Agent: {agent_name}\nJudge: {judge_name}\nOutput: {runs_dir}")
        records = run_agent_tasks(
            setup_llm(primary_model=agent_name, backup_models=[]),
            model_name=agent_name, tasks=tasks, task_delay_seconds=args.delay,
            runs_dir=runs_dir, skip_existing=args.resume, workers=args.workers,
        )
        # Retry passes: tasks that still failed after the proxy's own retries (429/5xx/timeouts)
        # are run again, only those; finished tasks are reused from runs_dir.
        for attempt in range(1, args.retry_passes + 1):
            failed = [r["task_id"] for r in records if r.get("error")]
            if not failed:
                break
            logger.warning("Agent retry pass %d/%d for failed tasks %s (waiting %ss first)",
                           attempt, args.retry_passes, failed, args.retry_wait)
            time.sleep(args.retry_wait)
            records = run_agent_tasks(
                setup_llm(primary_model=agent_name, backup_models=[]),
                model_name=agent_name, tasks=tasks, runs_dir=runs_dir, skip_existing=True, workers=args.workers,
            )
        _judge_and_summarize(records, runs_dir, judge_name, None if args.no_self_judge else agent_name, args)
    else:
        runs_dir = Path(args.runs)
        records = load_run_records(runs_dir, [t.task_id for t in tasks])
        if not records:
            sys.exit(f"No saved runs found in {runs_dir}")
        _judge_and_summarize(records, runs_dir, _setting("judge_model", args.judge), args.self_judge, args)


if __name__ == "__main__":
    main()
