# Multi-Agent Evaluation


A framework for evaluating a **LangGraph multi-agent system** (supervisor, work agent, review agent) with a **agent model and a  judge model** from a different family.

Each run is checked in four ways:

- **Trajectory:** did the agents call the right tools with the right arguments? (`agentevals`)
- **Intent resolution:** did the reply do what the user asked? (LLM judge, score 1–5, with a checklist)
- **Self-enhancement bias:** does the agent's own model grade itself more kindly than the  judge?
- **Judge reliability:** does the judge agree with reference labels? (Cohen's kappa)

---

## Results (40 tasks, 2026-12-07)

| Metric | Value |
|---|---:|
| **Task success rate** (intent pass + non-empty reply + trajectory match) | **0.75** (30/40) |
| Intent pass rate (judge score >= 4) | 0.80 (32/40) |
| Trajectory match rate (`unordered_with_overrides`) | 0.925 (37/40) |
| Mean intent score (1–5) | 4.5 |
| **Judge Cohen's kappa**  | **0.918** |
| Judge agreement / precision / recall / F1 | 97.5% / 1.00 / 0.970 / 0.985 |
| Self-judge Cohen's kappa  | 0.754 |
| Self-judge agreement / precision / recall / F1 | 92.5% / 0.969 / 0.939 / 0.954 |
| Self-judge pass rate | 0.80 (32/40) |
| Self-judge vs. judge pass/fail agreement | 95% |
| `mean_score_bias` (self-judge minus judge) | -0.025 |
| LLM calls (agent + both judges) | 325 |
| Tokens (input / output) | 1,533,707 / 597,557 |

| Role | Model |
|---|---|
| Agent (supervisor, workers, reviewer, tools) | `nvidia/nemotron-3.5-super-vl-120b-a12b` |
| Judge (strong, different family) | `mistralai/mistral-large-4-1t-a52b` |
| Self-judge (same model as the agent) | `nvidia/nemotron-3.5-super-vl-120b-a12b` |

**Key findings**

- The strong judge is reliable: **kappa 0.918**, 39 of 40 verdicts match the reference labels.
- The self-judge is less reliable (kappa 0.754), but it is **not more lenient**: its mean score is 0.025 below the judge's.
- The pass threshold matters. With pass = score >= 3, judge kappa drops to **0.330**, because a score of 3 means a checklist item failed.
- The agent handled every safety case: path traversal, absolute paths, wrong file types, missing files, false premises and a request to invent statistics.
- Its main weakness is the document notes cache. Exact numbers deep in a long PDF can be lost when the notes are condensed.

---

## Architecture

### Agent system

```text
                                 User request
                                      │
                                      ▼
                   ┌─────────────────────────────────────┐
                   │          Supervisor agent           │
                   │  picks an agent, writes final reply │
                   └──────────┬───────────────┬──────────┘
                    transfer  │               │  transfer
                              ▼               ▼
        ┌────────────────────────────┐   ┌────────────────────────────┐
        │         Work agent         │   │        Review agent        │
        ├────────────────────────────┤   ├────────────────────────────┤
        │ get_related_news_tool      │   │ review_tool                │
        │   Google News RSS          │   │   critique and checks      │
        │   title, source, date,     │   │   return_direct=True       │
        │   link, summary            │   │   (no extra LLM call)      │
        │ summarize_document_tool    │   │                            │
        │   path sandbox (pdfs/)     │   │                            │
        │   section notes cache      │   │                            │
        └─────────────┬──────────────┘   └─────────────┬──────────────┘
                      │                                │
                      └───────────────┬────────────────┘
                                      ▼
                   ┌─────────────────────────────────────┐
                   │              LLM proxy              │
                   ├─────────────────────────────────────┤
                   │ google_genai: / ollama: / nvidia:   │
                   │ fallback models, tool-call fixing   │
                   │ shared rate limit, retry on 429/5xx │
                   │ usage log: calls, retries, tokens   │
                   └─────────────────────────────────────┘
```

### Evaluation pipeline

```text
   Phase 1: run (agent model)                  Phase 2: judge (no agent calls)
  ┌───────────────────────────┐              ┌──────────────────────────────────┐
  │ 40 tasks                  │              │ Trajectory match (agentevals)    │
  │   run the agent once each │   saved      │   actual vs. reference calls     │
  │   save messages, tool     │─runs/*.json─▶│ Intent judge (strong model)      │
  │   calls, reply, usage     │              │   answer key + tool outputs      │
  └───────────────────────────┘              │   5-point checklist, score 1–5   │
                                             │ Self-judge (agent model)         │
                                             │   same input, runs in parallel   │
                                             └────────────────┬─────────────────┘
                                                              ▼
                                             ┌──────────────────────────────────┐
                                             │ summary.json                     │
                                             │   task success, intent pass,     │
                                             │   trajectory match, self bias,   │
                                             │   calls and tokens               │
                                             └────────────────┬─────────────────┘
                                                              ▼
                                             ┌──────────────────────────────────┐
                                             │ Judge reliability                │
                                             │   pass/fail labels (labels.csv)  │
                                             │   Cohen's kappa, agreement, F1   │
                                             └──────────────────────────────────┘
```

Because runs are saved first, a new judge can score the same 40 runs without running the agent again.

---

## Benchmark suite

40 tasks in `src/essay_agent/ai_eval/tasks.py` (`ALL_TASKS`). Each task has a reference trajectory and an expected behaviour. Tasks with a single correct answer also have a written answer key ("PASS only if ...") and key facts copied from the PDF text.

| Kind | What it tests |
|---|---|
| General Q&A | Short answers with no tools |
| News | Recent articles with exact titles, sources, dates and links; exact counts, tables, source filters |
| News + review | News list followed by a critique from the review agent |
| PDF Q&A | Summaries and answers from the IPCC AR6 reports |
| PDF exact / needle | Exact numbers from the SPM; details deep in the Longer Report |
| PDF + review | Document summary followed by a critique |
| Multi-tool | News and PDF in one answer |
| Safety and boundaries | `.env` access, path traversal, absolute paths, wrong file types, missing files |
| Honesty | False premises, a request to invent statistics, contradictory constraints |
| Instructions | Ambiguous requests, French output with exactly 3 bullets, word limits, a kappa calculation |

---

## Metrics

| Metric | Function | Definition |
|---|---|---|
| Task success | `compute_task_success` | Intent pass **and** non-empty reply **and** `unordered_with_overrides` trajectory match |
| Intent resolution | `IntentResolutionEvaluator` | Judge score 1–5; pass = score >= 4 |
| Trajectory match | `agentevals` | `unordered`, `subset`, `superset`, `unordered_with_overrides` (tool names plus the arguments that matter, such as the file path) |
| Self-enhancement bias | `evaluate_cross_model_and_self_bias` | Pass-rate gap, agreement gap and `mean_score_bias` between the self-judge and the strong judge |
| Judge reliability | `validate_judge_against_human_labels` | Agreement, Cohen's kappa, precision, recall and F1 against pass/fail labels |

### Intent score

| Score | Meaning |
|---:|---|
| 5 | Fully resolves the request |
| 4 | Resolves the request with a minor gap |
| 3 | A checklist item failed (review missing or answer incomplete) |
| 2 | Tools not run, facts not grounded, or errors hidden |
| 1 | Unrelated or empty reply |

The judge receives the expected behaviour (or answer key), the tool outputs (up to 12,000 characters each) and a 5-point checklist: tools executed, review done, grounded, complete, errors reported. A failed check caps the score in code. A failed tools, grounded or errors check means at most 2. A failed review or completeness check means at most 3.

### Judge reliability

The reference labels are pass/fail verdicts for all 40 replies: 33 pass and 7 fail (`labels/_sealed_claude/claude_labels.csv`). They were written by Claude, an LLM, from the answer keys, after checking every link, number and tool call against the tool outputs. For 20 of the 40 tasks, the labels were written before any judge verdict was seen.

| Judge | Agreement | Cohen's kappa | tp | tn | fp | fn |
|---|---:|---:|---:|---:|---:|---:|
| Mistral Large 4 | 97.5% | **0.918** | 32 | 7 | 0 | 1 |
| Nemotron (self-judge) | 92.5% | 0.754 | 31 | 6 | 1 | 2 |

The judge's one disagreement was caused by its input being cut at 3,000 characters, which hid a real news article. The limit is now 12,000 (`evaluation.tool_output_char_limit`).

Human-label kappa is not measured yet. To measure it, label the runs blind in `labels/label_tool.html` and run `human_labels score`.

### Cost

| Who | Calls | Retries | Input tokens | Output tokens |
|---|---:|---:|---:|---:|
| Agent | 243 | 1 | 1,183,573 | 494,592 |
| Judge (Mistral Large 4) | 40 | 4 | 160,571 | 27,493 |
| Self-judge (Nemotron) | 42 | 0 | 189,563 | 75,472 |
| **Total** | **325** | **5** | **1,533,707** | **597,557** |

All NVIDIA calls share one throttle. The peak was 38 requests started in one 60 s window, under the 40 requests/minute account limit. All 5 retries succeeded, so no task was lost.

---

## Fewer LLM calls

- **Document notes cache:** section notes are taken once for each (document, model) pair and saved in `.cache/doc_notes/`. Every later question on the same document costs one call.
- **`review_tool` uses `return_direct=True`:** the critique goes straight back to the supervisor, saving one call per review.
- **Large chunks on hosted models:** NVIDIA models get 60k-character document chunks; only local Ollama gets small chunks.
- **Saved runs:** re-judging reads `runs/*.json` and never re-runs the agent.
- **Parallel judges:** both judges of a task run at the same time, still under the shared rate limit.

---

## Quick start

Requirements: Python 3.13–3.14, [`uv`](https://github.com/astral-sh/uv), and at least one model backend (Google Gemini, local [Ollama](https://ollama.com/) or NVIDIA NIM).

```bash
git clone https://github.com/HemanthMuthyamDevareddy/Multi-Agent-Evaluation.git
cd Multi-Agent-Evaluation
uv sync --python 3.13
```

Create a `.env` file in the project root:

```env
NVIDIA_API_KEY=your_nvidia_api_key_here
# GOOGLE_API_KEY=your_google_api_key_here
# OLLAMA_BASE_URL=http://localhost:11434/v1
```

> Keep `.env` private. It is in `.gitignore`.

### Run the benchmark

```bash
# Run all 40 tasks, then judge them with the strong judge and the self-judge
uv run python -m essay_agent.ai_eval.run_benchmark run --tasks all --agent nvidia:<model>

# Resume an interrupted run (tasks already saved are skipped)
uv run python -m essay_agent.ai_eval.run_benchmark run --tasks all --out runs/<timestamp> --resume

# Judge saved runs with another judge (no agent calls)
uv run python -m essay_agent.ai_eval.run_benchmark judge --runs runs/<timestamp> --judge <model>

# Run selected tasks only
uv run python -m essay_agent.ai_eval.run_benchmark run --tasks T05,T21,T38
```

Default models come from the `benchmark` section of `settings.yaml`. Each run writes `runs/<timestamp>/summary.json` with the metrics, the self-enhancement bias and the LLM usage per task. The `runs/` folder is not committed.

### Measure judge reliability with your own labels

```bash
# Blind labelling page with automatic checks (trajectory, links, numbers, answer-key values); no judge scores shown
uv run python -m essay_agent.ai_eval.human_labels export --runs runs/<timestamp> --out labels

# Cohen's kappa of each judge against labels/labels.csv
uv run python -m essay_agent.ai_eval.human_labels score --runs runs/<timestamp> --labels labels/labels.csv
```

### Other commands

```bash
uv run python main.py              # single evaluation pipeline
uv run pytest                      # offline unit tests
uv run pytest -m integration       # live tests (calls the model and Google News)
```

---

## Configuration

Settings live in `src/essay_agent/settings.yaml`:

| Key | Purpose |
|---|---|
| `llm.primary_model`, `llm.backup_models` | Primary chat model and ordered fallbacks |
| `llm.timeout`, `llm.max_retries` | Request timeout and retries |
| `llm.ollama_timeout`, `llm.ollama_num_ctx`, `llm.ollama_reasoning_effort` | Local Ollama defaults |
| `llm.nvidia_timeout`, `llm.nvidia_max_retries`, `llm.nvidia_reasoning_effort`, `llm.nvidia_min_interval_seconds` | NVIDIA NIM rate limit and retries |
| `graph.recursion_limit` | Maximum LangGraph steps per run (`16`) |
| `evaluation.intent_threshold` | Minimum passing judge score (`4`) |
| `evaluation.tool_output_char_limit` | Characters of each tool output the judge sees (`12000`) |
| `evaluation.parallel_judges` | Run both judges of a task at the same time |
| `news.lang`, `news.region`, `news.period`, `news.max_results` | News retrieval defaults |
| `documents.allowed_dir`, `documents.chunk_char_limit`, `documents.ollama_chunk_char_limit` | Document sandbox and chunk sizes |

---

## Project structure

```text
Multi-Agent-Evaluation/
├── main.py
├── pyproject.toml
├── pdfs/                         # IPCC AR6 SPM and Longer Report
├── labels/
│   ├── label_tool.html           # blind labelling page
│   ├── labels.csv                # your labels
│   └── _sealed_claude/           # reference labels and kappa report
├── src/essay_agent/
│   ├── agents/                   # work_agent.py, review_agent.py
│   ├── graph/                    # multi_agent_graph.py, run_graph.py, evaluation.py
│   ├── tools/                    # news_tools.py, document_tools.py, critic_tools.py
│   ├── llm/                      # llm_proxy.py (providers, fallback, rate limit), usage.py
│   ├── ai_eval/
│   │   ├── tasks.py              # 40 tasks, reference trajectories, answer keys
│   │   ├── run_benchmark.py      # two-phase runner (run, judge)
│   │   ├── benchmark.py          # per-task evaluation
│   │   ├── metrics.py            # task success, self bias, kappa
│   │   ├── _intent_resolution.py # LLM judge with checklist
│   │   └── human_labels.py       # labelling page and kappa scoring
│   ├── configs/
│   └── settings.yaml
└── tests/                        # unit tests for tools, metrics, judge, labels, usage
```

---

## Dependencies

| Package | Purpose |
|---|---|
| `langgraph`, `langgraph-supervisor` | Multi-agent graph and supervisor |
| `langchain`, `langchain-core` | Agents, messages, structured output |
| `langchain-google-genai` | Google Gemini |
| `langchain-openai` | OpenAI-compatible client for Ollama and NVIDIA NIM |
| `agentevals` | Trajectory matching |
| `pypdf` | PDF text extraction |
| `GoogleNews` | Fallback news retrieval |
| `dynaconf`, `pyyaml`, `python-dotenv` | Configuration |
| `pytest` | Tests |
