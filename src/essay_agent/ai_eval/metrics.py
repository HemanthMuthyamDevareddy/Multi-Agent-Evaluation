from dataclasses import dataclass
from typing import Any, Optional, Sequence


@dataclass(frozen=True)
class EvaluationSample:
    """Normalized per-task evaluation record used for reliability and bias metrics."""

    task_id: str
    passed: bool
    score: float


def compute_task_success(
    *,
    intent_score: float,
    intent_threshold: float = 3.0,
    intent_result: str = "pass",
    final_response: str = "",
    trajectory_results: Optional[dict[str, Any]] = None,
    required_trajectory_modes: Sequence[str] = ("unordered_with_overrides",),
) -> dict[str, Any]:
    """Compute composite task_success from intent resolution, non-empty response, and trajectory checks."""
    intent_passed = intent_result == "pass" and float(intent_score) >= float(intent_threshold)
    text = (final_response or "").strip()
    has_valid_response = bool(text) and text != "No response generated"

    trajectory_passed: Optional[bool] = None
    if trajectory_results:
        mode_outcomes: list[bool] = []
        for mode in required_trajectory_modes:
            mode_res = trajectory_results.get(mode)
            if isinstance(mode_res, dict) and "score" in mode_res:
                mode_outcomes.append(bool(mode_res["score"]))
        if mode_outcomes:
            trajectory_passed = all(mode_outcomes)

    if trajectory_passed is None:
        task_success = intent_passed and has_valid_response
    else:
        task_success = intent_passed and has_valid_response and trajectory_passed

    return {
        "task_success": task_success,
        "intent_passed": intent_passed,
        "trajectory_passed": trajectory_passed,
        "has_valid_response": has_valid_response,
    }


def compute_confusion_counts(
    human_labels: Sequence[bool],
    judge_labels: Sequence[bool],
) -> dict[str, int]:
    """Compute binary confusion matrix counts (tp, tn, fp, fn) from paired boolean labels."""
    if len(human_labels) != len(judge_labels):
        raise ValueError(
            f"Label lengths must match (got human={len(human_labels)}, judge={len(judge_labels)})."
        )
    if not human_labels:
        raise ValueError("Cannot compute reliability metrics on empty label sequences.")

    tp = tn = fp = fn = 0
    for h_raw, j_raw in zip(human_labels, judge_labels):
        h = bool(h_raw)
        j = bool(j_raw)
        if h and j:
            tp += 1
        elif not h and not j:
            tn += 1
        elif not h and j:
            fp += 1
        else:
            fn += 1

    return {"tp": tp, "tn": tn, "fp": fp, "fn": fn}


def compute_judge_reliability(
    human_labels: Sequence[bool],
    judge_labels: Sequence[bool],
) -> dict[str, Any]:
    """Compute percent agreement, Cohen's kappa, precision, recall, and F1 against human labels."""
    counts = compute_confusion_counts(human_labels, judge_labels)
    tp, tn, fp, fn = counts["tp"], counts["tn"], counts["fp"], counts["fn"]
    n = tp + tn + fp + fn

    p_o = (tp + tn) / n
    p_human_pos = (tp + fn) / n
    p_judge_pos = (tp + fp) / n
    p_human_neg = (tn + fp) / n
    p_judge_neg = (tn + fn) / n
    p_e = (p_human_pos * p_judge_pos) + (p_human_neg * p_judge_neg)

    if p_e == 1.0:
        kappa = 1.0 if p_o == 1.0 else 0.0
    else:
        kappa = (p_o - p_e) / (1.0 - p_e)

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

    return {
        "n": n,
        "agreement_rate": p_o,
        "percent_agreement": round(p_o * 100.0, 4),
        "cohens_kappa": round(kappa, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1_score": round(f1, 4),
        "confusion_matrix": counts,
    }


def compute_self_enhancement_bias(
    self_judge_samples: Sequence[EvaluationSample],
    cross_judge_samples: Sequence[EvaluationSample],
    *,
    max_gap_pct: float = 5.0,
) -> dict[str, Any]:
    """Measure self-enhancement bias comparing self-judged vs cross-model-judged evaluations."""
    if len(self_judge_samples) != len(cross_judge_samples):
        raise ValueError(
            f"Sample counts must match (got self={len(self_judge_samples)}, cross={len(cross_judge_samples)})."
        )
    if not self_judge_samples:
        raise ValueError("Cannot compute self-enhancement bias on empty samples.")

    self_by_id = {s.task_id: s for s in self_judge_samples}
    cross_by_id = {c.task_id: c for c in cross_judge_samples}
    if set(self_by_id.keys()) != set(cross_by_id.keys()):
        raise ValueError("Self-judge and cross-judge task_id sets must match exactly.")

    n = len(self_judge_samples)
    self_passes = 0
    cross_passes = 0
    pairwise_agreements = 0
    self_score_sum = 0.0
    cross_score_sum = 0.0

    for task_id in self_by_id:
        s_item = self_by_id[task_id]
        c_item = cross_by_id[task_id]
        if s_item.passed:
            self_passes += 1
        if c_item.passed:
            cross_passes += 1
        if s_item.passed == c_item.passed:
            pairwise_agreements += 1
        self_score_sum += float(s_item.score)
        cross_score_sum += float(c_item.score)

    self_pass_rate = self_passes / n
    cross_pass_rate = cross_passes / n
    pass_rate_gap_pct = abs(self_pass_rate - cross_pass_rate) * 100.0
    signed_pass_rate_bias_pct = (self_pass_rate - cross_pass_rate) * 100.0

    pairwise_agreement = pairwise_agreements / n
    agreement_gap_pct = (1.0 - pairwise_agreement) * 100.0

    mean_self_score = self_score_sum / n
    mean_cross_score = cross_score_sum / n
    mean_score_bias = mean_self_score - mean_cross_score

    return {
        "n": n,
        "self_pass_rate": round(self_pass_rate, 4),
        "cross_pass_rate": round(cross_pass_rate, 4),
        "pass_rate_gap_pct": round(pass_rate_gap_pct, 4),
        "signed_pass_rate_bias_pct": round(signed_pass_rate_bias_pct, 4),
        "pairwise_agreement_pct": round(pairwise_agreement * 100.0, 4),
        "agreement_gap_pct": round(agreement_gap_pct, 4),
        "mean_self_score": round(mean_self_score, 4),
        "mean_cross_score": round(mean_cross_score, 4),
        "mean_score_bias": round(mean_score_bias, 4),
        "within_threshold": pass_rate_gap_pct < max_gap_pct and agreement_gap_pct < max_gap_pct,
        "max_gap_pct": max_gap_pct,
    }
