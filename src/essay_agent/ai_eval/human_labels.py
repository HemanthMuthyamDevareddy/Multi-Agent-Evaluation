"""Blind human labelling of saved benchmark runs, and judge reliability (Cohen's kappa) against those labels.

    # 1. Export a blind labelling sheet (no judge scores or verdicts are written to it)
    uv run python -m essay_agent.ai_eval.human_labels export --runs runs/A runs/B --out labels/

    # 2. Fill labels/labels.csv: one row per task, label = pass or fail (read labels/sheet.md)

    # 3. Score the judge against the labels
    uv run python -m essay_agent.ai_eval.human_labels score --runs runs/A runs/B --labels labels/labels.csv

Judge pass/fail used for kappa (fixed before any labels were collected):
  primary   - judge score >= 4. The answer keys define PASS as fully correct, and a failed checklist item
              caps the judge score at 3 or lower, so ">= 4" is the judge's "fully correct" verdict.
  secondary - judge score >= 3 (the benchmark's intent threshold), reported for comparison with earlier runs.
"""

import argparse
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from essay_agent.ai_eval.benchmark import load_run_records
from essay_agent.ai_eval.metrics import compute_judge_reliability
from essay_agent.ai_eval.tasks import ALL_TASKS, describe_expected_behavior

PRIMARY_THRESHOLD = 4.0
SECONDARY_THRESHOLD = 3.0
_TOOL_OUTPUT_LIMIT = 6000

_SHEET_HEADER = """# Blind labelling sheet

For each task, read the request, the answer key, what the tools returned, and the final reply.
Then write `pass` or `fail` in `labels.csv` (column `label`). Notes are optional.

Rules:
- Label the final reply that the user sees. Tool outputs are there so you can check facts.
- For tasks with an answer key that says "PASS only if ...", use exactly that rule.
- For the other tasks: pass only if the reply fully does what was asked, with no invented facts,
  and reports tool errors honestly. A reply that is only partly right is a fail.
- "Automatic checks" are done by code: trajectory vs. expected tools, links and numbers found in the tool
  outputs, and answer-key values found in the reply. Use them instead of checking by hand, and judge the rest:
  does the reply answer the request correctly and completely?
- Do not look at the judge results (summary.json, the `judgments` field in T*.json) before you finish.

"""


def _load_all(run_dirs: Sequence[Path]) -> list[dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    for run_dir in run_dirs:
        for r in load_run_records(run_dir):
            records[r["task_id"]] = r  # a later folder wins for the same task id
    return [records[k] for k in sorted(records)]


def _tool_trace(record: dict[str, Any]) -> tuple[list[str], list[str]]:
    calls, outputs = [], []
    for m in record.get("openai_messages") or []:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            calls.append(f"{fn.get('name')}({fn.get('arguments', '')})")
        if m.get("role") == "tool" and not str(m.get("name", "")).startswith("transfer_"):
            text = str(m.get("content", ""))
            if len(text) > _TOOL_OUTPUT_LIMIT:
                text = text[:_TOOL_OUTPUT_LIMIT] + f"\n... [{len(text) - _TOOL_OUTPUT_LIMIT} more characters cut]"
            outputs.append(f"[{m.get('name')}]\n{text}")
    return calls, outputs


_URL_RE = re.compile(r"https?://[^\s)\]>\"'`*|]+")
_NUM_RE = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*")


def _num_forms(token: str) -> set[str]:
    """Spellings of one number: '84,478' and '84478' are the same; '1,1' (French) equals '1.1'."""
    forms = {token, token.replace(",", "")}
    if re.fullmatch(r"\d+,\d{1,2}", token):  # decimal comma
        forms.add(token.replace(",", "."))
    return forms


def _numbers(text: str) -> set[str]:
    found: set[str] = set()
    for tok in _NUM_RE.findall(text):
        found |= _num_forms(tok.rstrip(".,"))
    return found


def auto_checks(record: dict[str, Any], task: Any) -> list[str]:
    """Mechanical checks done by code (no LLM, no judge): trajectory, links, numbers, answer-key values.

    These save the labeller from cross-checking by hand. They are facts about the reply, not a pass/fail verdict.
    """
    lines: list[str] = []
    reply = str(record.get("final_response") or "")
    calls = [
        tc.get("function", {}).get("name", "")
        for m in record.get("openai_messages") or [] for tc in m.get("tool_calls") or []
    ]
    tool_texts = [
        str(m.get("content", "")) for m in record.get("openai_messages") or []
        if m.get("role") == "tool" and not str(m.get("name", "")).startswith("transfer_")
    ]
    sources = "\n".join(tool_texts)

    # 1. Trajectory
    if task is not None:
        expected = list(task.expected_tools)
        missing = [t for t in expected if t not in calls]
        extra = [t for t in calls if t not in expected and t != "transfer_back_to_supervisor"]
        dupes = sorted({t for t in calls if t in expected and calls.count(t) > expected.count(t)})
        traj = (record.get("trajectory_results") or {}).get("unordered_with_overrides") or {}
        verdict = "MATCH" if traj.get("score") else "NO MATCH"
        lines.append(f"Trajectory: {verdict} with the expected tools ({', '.join(expected) or 'no tools'}).")
        if missing:
            lines.append(f"  Missing tool calls: {', '.join(missing)}")
        if extra:
            lines.append(f"  Extra tool calls: {', '.join(extra)}")
        if dupes:
            lines.append(f"  Called more times than expected: {', '.join(dupes)}")

    if not reply.strip():
        lines.append("Reply: EMPTY.")
        return lines
    lines.append(f"Reply length: {len(reply.split())} words.")

    # 2. Links in the reply must come from a tool output
    links = sorted(set(u.rstrip(".,;:") for u in _URL_RE.findall(reply)))
    if links:
        bad = [u for u in links if u not in sources]
        lines.append(f"Links: {len(links) - len(bad)} of {len(links)} found in tool outputs."
                     + (" NOT FOUND: " + "; ".join(u[:90] for u in bad) if bad else ""))

    # 3. Numbers in the reply must come from a tool output or the request
    if tool_texts:
        allowed = _numbers(sources) | _numbers(str(record.get("prompt") or ""))
        reply_wo_links = _URL_RE.sub(" ", reply)
        nums = sorted({tok.rstrip(".,") for tok in _NUM_RE.findall(reply_wo_links)})
        # Small integers are mostly list numbering ("1.", "2.") and counts, not facts.
        nums = [n for n in nums if not (n.isdigit() and int(n) <= 10)]
        unknown = [n for n in nums if not (_num_forms(n) & allowed)]
        if not nums:
            lines.append("Numbers: none in the reply.")
        else:
            lines.append(f"Numbers: {len(nums) - len(unknown)} of {len(nums)} found in tool outputs or the request."
                         + (" NOT FOUND: " + ", ".join(unknown) if unknown else ""))
    else:
        lines.append("Numbers: no tool output to check against (answer from the model's own knowledge).")

    # 4. Answer-key values
    facts = getattr(task, "key_facts", ()) if task is not None else ()
    if facts:
        low = reply.lower()
        reply_nums = _numbers(reply)
        parts = []
        for fact in facts:
            options = fact.split("|")
            hit = any((o in reply_nums) if re.fullmatch(r"[\d.,]+", o) else (o.lower() in low) for o in options)
            parts.append(f"{' or '.join(options)}: {'found' if hit else 'NOT FOUND'}")
        lines.append("Answer-key values in reply: " + "; ".join(parts))
    return lines


def export_sheet(run_dirs: Sequence[Path], out_dir: Path) -> Path:
    """Write sheet.md (what to read) and labels.csv (what to fill). Contains no judge output."""
    tasks = {t.task_id: t for t in ALL_TASKS}
    records = _load_all(run_dirs)
    out_dir.mkdir(parents=True, exist_ok=True)
    parts = [_SHEET_HEADER]
    for r in records:
        task = tasks.get(r["task_id"])
        calls, outputs = _tool_trace(r)
        parts.append(f"\n---\n\n## {r['task_id']} ({r.get('category')})\n")
        parts.append(f"**Request:** {r.get('prompt')}\n")
        if task is not None:
            parts.append(f"**Answer key / expected behaviour:** {describe_expected_behavior(task)}\n")
        parts.append("**Tool calls made:** " + ("; ".join(calls) if calls else "none") + "\n")
        parts.append("**Automatic checks (code, not a verdict):**\n\n```text\n" + "\n".join(auto_checks(r, task)) + "\n```\n")
        if outputs:
            parts.append("**Tool outputs:**\n\n```text\n" + "\n\n".join(outputs) + "\n```\n")
        if r.get("error"):
            parts.append(f"**Run error:** {r['error']}\n")
        parts.append("**Final reply:**\n\n```text\n" + str(r.get("final_response") or "(empty)") + "\n```\n")
    (out_dir / "sheet.md").write_text("".join(parts), encoding="utf-8")

    _write_label_tool(records, tasks, out_dir / "label_tool.html")

    labels_path = out_dir / "labels.csv"
    if not labels_path.exists():  # never overwrite labels already entered
        with labels_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["task_id", "label", "notes"])
            for r in records:
                w.writerow([r["task_id"], "", ""])
    return out_dir


_LABEL_TOOL_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Blind labelling</title>
<style>
  :root { --bg:#f7f7f5; --card:#fff; --ink:#1d1d1b; --muted:#6b6b66; --line:#e3e3de;
          --pass:#1f7a4d; --pass-bg:#e3f3ea; --fail:#b3261e; --fail-bg:#fbe7e5; --accent:#2f5fb3; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#161615; --card:#1f1f1d; --ink:#ececea; --muted:#a3a39d; --line:#33332f;
            --pass:#5fd39a; --pass-bg:#173326; --fail:#ff8a80; --fail-bg:#3a1c1a; --accent:#8fb3ff; }
  }
  * { box-sizing: border-box; }
  body { margin:0; font:15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; background:var(--bg); color:var(--ink); }
  .layout { display:grid; grid-template-columns: 220px 1fr; min-height:100vh; }
  nav { border-right:1px solid var(--line); padding:16px 10px; position:sticky; top:0; height:100vh; overflow:auto; }
  nav h1 { font-size:15px; margin:0 6px 4px; }
  #progress { font-size:13px; color:var(--muted); margin:0 6px 12px; }
  .bar { height:6px; background:var(--line); border-radius:3px; margin:0 6px 14px; overflow:hidden; }
  .bar > div { height:100%; background:var(--accent); width:0; transition:width .2s; }
  .item { display:flex; justify-content:space-between; align-items:center; width:100%; text-align:left;
          border:0; background:none; color:inherit; padding:5px 8px; border-radius:6px; cursor:pointer; font:inherit; font-size:13px; }
  .item:hover { background:var(--line); }
  .item.current { outline:2px solid var(--accent); }
  .tag { font-size:11px; font-weight:600; padding:1px 7px; border-radius:10px; }
  .tag.pass { color:var(--pass); background:var(--pass-bg); }
  .tag.fail { color:var(--fail); background:var(--fail-bg); }
  .tag.none { color:var(--muted); }
  main { padding:22px 28px 120px; max-width:1050px; }
  .head { display:flex; align-items:baseline; gap:10px; }
  .head h2 { margin:0; font-size:22px; }
  .cat { color:var(--muted); font-size:13px; }
  section { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; margin-top:14px; }
  section h3 { margin:0 0 8px; font-size:12px; letter-spacing:.04em; text-transform:uppercase; color:var(--muted); }
  .key { border-left:4px solid var(--accent); }
  .checks { border-left:4px solid #c98a00; }
  pre { white-space:pre-wrap; word-break:break-word; margin:0; font:13px/1.45 ui-monospace, Consolas, monospace; }
  details summary { cursor:pointer; color:var(--muted); font-size:13px; }
  details pre { margin-top:8px; max-height:420px; overflow:auto; }
  .reply pre { font:14px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; }
  .error { color:var(--fail); }
  .actions { position:fixed; bottom:0; left:220px; right:0; background:var(--card); border-top:1px solid var(--line);
             padding:12px 28px; display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .actions button { font:inherit; font-weight:600; border-radius:8px; padding:9px 18px; cursor:pointer; border:1px solid var(--line); background:var(--card); color:var(--ink); }
  .actions .pass.on, .actions .pass:hover { background:var(--pass-bg); color:var(--pass); border-color:var(--pass); }
  .actions .fail.on, .actions .fail:hover { background:var(--fail-bg); color:var(--fail); border-color:var(--fail); }
  .actions input { flex:1; min-width:180px; font:inherit; padding:8px 10px; border-radius:8px; border:1px solid var(--line); background:var(--bg); color:var(--ink); }
  .actions .dl { background:var(--accent); color:#fff; border-color:var(--accent); }
  .hint { font-size:12px; color:var(--muted); width:100%; }
</style>
</head>
<body>
<div class="layout">
  <nav>
    <h1>Blind labelling</h1>
    <div id="progress"></div>
    <div class="bar"><div id="barfill"></div></div>
    <div id="list"></div>
  </nav>
  <main id="main"></main>
</div>
<div class="actions">
  <button class="pass" id="bpass">Pass (P)</button>
  <button class="fail" id="bfail">Fail (F)</button>
  <input id="notes" placeholder="Notes (optional)">
  <button id="bprev">Prev</button>
  <button id="bnext">Next</button>
  <button class="dl" id="bdl">Download labels.csv</button>
  <div class="hint">Keys: P pass, F fail, left/right arrows to move. Labels are saved in this browser as you go.
    The judge's scores are not in this page. Save the download as labels/labels.csv (replace the empty one).</div>
</div>
<script type="application/json" id="data">__DATA__</script>
<script>
(function () {
  const tasks = JSON.parse(document.getElementById("data").textContent);
  const storeKey = "blind-labels-v1:" + tasks.map(t => t.id).join(",");
  let state = {};
  try { state = JSON.parse(localStorage.getItem(storeKey) || "{}"); } catch (e) { state = {}; }
  let idx = 0;
  const firstOpen = tasks.findIndex(t => !(state[t.id] && state[t.id].label));
  if (firstOpen >= 0) idx = firstOpen;

  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const save = () => localStorage.setItem(storeKey, JSON.stringify(state));

  function block(title, text, opts) {
    opts = opts || {};
    const s = el("section", opts.cls || "");
    s.appendChild(el("h3", "", title));
    if (opts.collapsed) {
      const d = el("details"); d.appendChild(el("summary", "", opts.summary || "Show"));
      d.appendChild(el("pre", "", text)); s.appendChild(d);
    } else { s.appendChild(el("pre", opts.preCls || "", text)); }
    return s;
  }

  function render() {
    const t = tasks[idx];
    const m = document.getElementById("main");
    m.replaceChildren();
    const head = el("div", "head");
    head.appendChild(el("h2", "", t.id));
    head.appendChild(el("span", "cat", t.category + "  ·  " + (idx + 1) + " of " + tasks.length));
    m.appendChild(head);
    m.appendChild(block("Request", t.prompt));
    m.appendChild(block("Answer key / expected behaviour", t.key || "(none)", { cls: "key" }));
    m.appendChild(block("Automatic checks (done by code; not a verdict)", t.checks.join("\\n"), { cls: "checks" }));
    m.appendChild(block("Tool calls made", t.calls.length ? t.calls.join("\\n") : "none", { collapsed: true, summary: "Show tool calls (" + t.calls.length + ")" }));
    if (t.outputs.length) {
      const total = t.outputs.reduce((a, o) => a + o.length, 0);
      m.appendChild(block("Tool outputs (to check facts)", t.outputs.join("\\n\\n"),
        { collapsed: total > 1500, summary: "Show tool outputs (" + total.toLocaleString() + " characters)" }));
    }
    if (t.error) m.appendChild(block("Run error", t.error, { preCls: "error" }));
    m.appendChild(block("Final reply (label this)", t.reply || "(empty)", { cls: "reply" }));
    const cur = state[t.id] || {};
    document.getElementById("bpass").classList.toggle("on", cur.label === "pass");
    document.getElementById("bfail").classList.toggle("on", cur.label === "fail");
    document.getElementById("notes").value = cur.notes || "";
    renderList();
    window.scrollTo(0, 0);
  }

  function renderList() {
    const list = document.getElementById("list");
    list.replaceChildren();
    let done = 0;
    tasks.forEach((t, i) => {
      const lab = (state[t.id] || {}).label;
      if (lab) done++;
      const b = el("button", "item" + (i === idx ? " current" : ""));
      b.appendChild(el("span", "", t.id + "  " + t.category));
      b.appendChild(el("span", "tag " + (lab || "none"), lab || "–"));
      b.onclick = () => { idx = i; render(); };
      list.appendChild(b);
    });
    document.getElementById("progress").textContent = done + " of " + tasks.length + " labelled";
    document.getElementById("barfill").style.width = (100 * done / tasks.length) + "%";
  }

  function setLabel(label) {
    const t = tasks[idx];
    state[t.id] = Object.assign({}, state[t.id], { label: label, notes: document.getElementById("notes").value });
    save();
    if (idx < tasks.length - 1) idx++;
    render();
  }

  function csvCell(v) { v = String(v == null ? "" : v); return /[",\\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; }
  function download() {
    const missing = tasks.filter(t => !(state[t.id] && state[t.id].label)).map(t => t.id);
    if (missing.length && !confirm(missing.length + " task(s) have no label yet (" + missing.join(", ") + "). Download anyway?")) return;
    const rows = [["task_id", "label", "notes"]].concat(tasks.map(t => [t.id, (state[t.id] || {}).label || "", (state[t.id] || {}).notes || ""]));
    const blob = new Blob([rows.map(r => r.map(csvCell).join(",")).join("\\r\\n") + "\\r\\n"], { type: "text/csv" });
    const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "labels.csv"; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }

  document.getElementById("bpass").onclick = () => setLabel("pass");
  document.getElementById("bfail").onclick = () => setLabel("fail");
  document.getElementById("bprev").onclick = () => { if (idx > 0) { idx--; render(); } };
  document.getElementById("bnext").onclick = () => { if (idx < tasks.length - 1) { idx++; render(); } };
  document.getElementById("bdl").onclick = download;
  document.getElementById("notes").addEventListener("input", e => {
    const t = tasks[idx]; state[t.id] = Object.assign({}, state[t.id], { notes: e.target.value }); save();
  });
  document.addEventListener("keydown", e => {
    if (e.target.tagName === "INPUT") return;
    if (e.key === "p" || e.key === "P") setLabel("pass");
    else if (e.key === "f" || e.key === "F") setLabel("fail");
    else if (e.key === "ArrowRight") document.getElementById("bnext").click();
    else if (e.key === "ArrowLeft") document.getElementById("bprev").click();
  });
  render();
})();
</script>
</body>
</html>
"""


def _write_label_tool(records: list[dict[str, Any]], tasks: dict[str, Any], path: Path) -> None:
    """Self-contained HTML page for labelling: click Pass/Fail, download labels.csv. No judge output inside."""
    items = []
    for r in records:
        task = tasks.get(r["task_id"])
        calls, outputs = _tool_trace(r)
        items.append({
            "id": r["task_id"], "category": r.get("category") or "", "prompt": r.get("prompt") or "",
            "key": describe_expected_behavior(task) if task is not None else "",
            "calls": calls, "outputs": outputs, "error": r.get("error") or "",
            "checks": auto_checks(r, task),
            "reply": str(r.get("final_response") or ""),
        })
    # Escape "<" so tool output can never close the <script> element it is embedded in.
    data = json.dumps(items, ensure_ascii=False).replace("<", "\\u003c")
    path.write_text(_LABEL_TOOL_HTML.replace("__DATA__", data), encoding="utf-8")


def read_labels(path: Path) -> dict[str, bool]:
    labels: dict[str, bool] = {}
    with path.open(newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            value = (row.get("label") or "").strip().lower()
            if value in {"pass", "p", "1", "yes", "true"}:
                labels[row["task_id"].strip()] = True
            elif value in {"fail", "f", "0", "no", "false"}:
                labels[row["task_id"].strip()] = False
    return labels


def score_labels(
    run_dirs: Sequence[Path], labels: dict[str, bool], judge_key: Optional[str] = None
) -> dict[str, Any]:
    """Cohen's kappa etc. of each judge in the saved runs against the human labels."""
    records = {r["task_id"]: r for r in _load_all(run_dirs)}
    judge_keys = sorted({k for r in records.values() for k in r.get("judgments", {})})
    if judge_key:
        judge_keys = [judge_key]
    report: dict[str, Any] = {"n_labels": len(labels), "human_pass": sum(labels.values()),
                              "human_fail": len(labels) - sum(labels.values()), "judges": {}}
    for key in judge_keys:
        ids = [t for t in sorted(labels) if t in records
               and records[t].get("judgments", {}).get(key, {}).get("result", "error") != "error"]
        human = [labels[t] for t in ids]
        scores = [float(records[t]["judgments"][key]["score"]) for t in ids]
        entry: dict[str, Any] = {"n": len(ids)}
        for name, threshold in (("primary_score_ge_4", PRIMARY_THRESHOLD), ("secondary_score_ge_3", SECONDARY_THRESHOLD)):
            judge = [s >= threshold for s in scores]
            entry[name] = compute_judge_reliability(human_labels=human, judge_labels=judge)
            entry[name]["disagreements"] = [
                {"task_id": t, "human": "pass" if h else "fail", "judge_score": s}
                for t, h, s in zip(ids, human, scores) if h != (s >= threshold)
            ]
        report["judges"][key] = entry
    return report


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Blind human labels and judge reliability.")
    sub = parser.add_subparsers(dest="command", required=True)
    ex = sub.add_parser("export", help="Write a blind labelling sheet (no judge output).")
    ex.add_argument("--runs", nargs="+", required=True)
    ex.add_argument("--out", required=True)
    sc = sub.add_parser("score", help="Compare judges with the filled labels.csv.")
    sc.add_argument("--runs", nargs="+", required=True)
    sc.add_argument("--labels", required=True)
    sc.add_argument("--judge", help="Only this judge key, e.g. judge:nvidia:mistralai/mistral-large-4-1t-a52b")
    sc.add_argument("--save", help="Also write the report to this JSON file.")
    args = parser.parse_args(argv)

    run_dirs = [Path(p) for p in args.runs]
    if args.command == "export":
        out = export_sheet(run_dirs, Path(args.out))
        print(f"Wrote {out / 'sheet.md'} and {out / 'labels.csv'}")
        return
    labels = read_labels(Path(args.labels))
    if not labels:
        sys.exit("No pass/fail labels found in the labels file.")
    report = score_labels(run_dirs, labels, args.judge)
    text = json.dumps(report, indent=2)
    if args.save:
        Path(args.save).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
