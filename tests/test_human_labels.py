import json

from essay_agent.ai_eval.human_labels import export_sheet, read_labels, score_labels


def _record(task_id, score, reason="SECRET_JUDGE_REASON"):
    return {
        "task_id": task_id,
        "category": "pdf_exact",
        "prompt": f"prompt {task_id}",
        "final_response": f"reply {task_id}",
        "openai_messages": [
            {"role": "user", "content": "q"},
            {"role": "assistant", "tool_calls": [{"function": {"name": "summarize_document_tool", "arguments": "{}"}}]},
            {"role": "tool", "name": "summarize_document_tool", "content": "tool text"},
        ],
        "judgments": {"judge:x": {"score": score, "result": "pass" if score >= 3 else "fail", "reason": reason}},
        "error": None,
    }


def test_export_is_blind_and_kappa_uses_both_thresholds(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    scores = {"T21": 5, "T22": 3, "T23": 2, "T24": 5}
    for tid, s in scores.items():
        (runs / f"{tid}.json").write_text(json.dumps(_record(tid, s)), encoding="utf-8")

    out = export_sheet([runs], tmp_path / "labels")
    sheet = (out / "sheet.md").read_text(encoding="utf-8")
    assert "SECRET_JUDGE_REASON" not in sheet and "score" not in sheet.lower().split("answer key")[0]
    assert "1.1°C" in sheet  # T21 answer key is shown
    assert "tool text" in sheet and "reply T24" in sheet

    (out / "labels.csv").write_text("task_id,label,notes\nT21,pass,\nT22,fail,\nT23,fail,\nT24,pass,\n", encoding="utf-8")
    labels = read_labels(out / "labels.csv")
    report = score_labels([runs], labels)["judges"]["judge:x"]
    assert report["primary_score_ge_4"]["cohens_kappa"] == 1.0  # T22 (3) counts as fail at >= 4
    assert report["secondary_score_ge_3"]["percent_agreement"] == 75.0
    assert report["secondary_score_ge_3"]["disagreements"] == [{"task_id": "T22", "human": "fail", "judge_score": 3}]


def test_auto_checks_flag_unknown_numbers_links_and_missing_key_values():
    from essay_agent.ai_eval.human_labels import auto_checks
    from essay_agent.ai_eval.tasks import ALL_TASKS

    task = next(t for t in ALL_TASKS if t.task_id == "T23")
    record = {
        "prompt": task.prompt,
        "final_response": "Budgets: 500 GtCO2 and 1200 GtCO2. See https://x.test/a and https://evil.test/b",
        "openai_messages": [
            {"role": "assistant", "tool_calls": [{"function": {"name": "transfer_to_work_agent"}}]},
            {"role": "assistant", "tool_calls": [{"function": {"name": "summarize_document_tool"}}]},
            {"role": "tool", "name": "summarize_document_tool", "content": "500 GtCO2 and 1150 GtCO2 https://x.test/a"},
        ],
        "trajectory_results": {"unordered_with_overrides": {"score": True}},
    }
    text = "\n".join(auto_checks(record, task))
    assert "Trajectory: MATCH" in text
    assert "Links: 1 of 2" in text and "evil.test" in text
    assert "NOT FOUND: 1200" in text
    assert "500: found; 1150: NOT FOUND" in text
