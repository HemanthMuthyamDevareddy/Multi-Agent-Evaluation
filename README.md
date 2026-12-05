# Multi-Agent Evaluation

A **LangGraph-powered multi-agent framework** for evaluating LLM-based systems using **trajectory matching** (`agentevals`), **intent resolution** (`IntentResolutionEvaluator`), **composite task success**, **self-enhancement bias**, and **human-judge reliability** across a 20-task benchmark suite.

The framework uses a **Supervisor → Worker / Reviewer** architecture supporting **Google Gemini** (`google_genai:gemini-4-hydrogen` primary with automatic fallback to `gemini-3.5-flash-lite` and `gemini-3.6-flash`), **local Ollama** (`ollama:<model>`), and **NVIDIA NIM** (`nvidia:<model>`).

---

## Architecture

```text
                         User Query
                             │
                             ▼
                  ┌─────────────────────┐
                  │   Supervisor Agent  │
                  └──────────┬──────────┘
                             │
                    ┌────────┴────────┐
                    ▼                 ▼
             ┌─────────────┐   ┌─────────────┐
             │ Work Agent  │   │ Review Agent│
             ├─────────────┤   ├─────────────┤
             │ News Search │   │   Critique  │
             │ PDF Summary │   │ Validation  │
             └──────┬──────┘   └──────┬──────┘
                    │                 │
                    └────────┬────────┘
                             ▼
                  ┌─────────────────────┐
                  │   Evaluation Layer  │
                  ├─────────────────────┤
                  │ Trajectory Matching │
                  │ Intent Resolution   │
                  └─────────────────────┘
```

---

## Features

- Multi-agent orchestration with **LangGraph** and **`langgraph-supervisor`** (`output_mode="full_history"`)
- Multi-provider LLM proxy (`google_genai:`, `ollama:`, `nvidia:`) with automatic failover via `FallbackChatModel` and textual/zero-arg tool-call normalization via `ToolCallNormalizingChatModel`
- Single-execution evaluation pipeline ensuring trajectory and intent evaluators inspect the exact same execution trace
- Recent news retrieval via Google News public RSS (with `GoogleNews` fallback) returning structured metadata (`title`, `summary`, `source`, `date`, `link`)
- Path-validated, context-aware chunked PDF/document summarization (`pypdf`)
- Automated content critique (`review_agent` + `critic_review`)
- Trajectory matching (`unordered`, `subset`, `superset`, `unordered_with_overrides`) via `agentevals`
- Structured LLM-as-a-judge intent resolution scoring (`1–5`) with plain-text regex fallback
- 20-task benchmark suite (`BENCHMARK_TASKS`) with composite `task_success_rate`, cross-model `self_enhancement_bias`, and `judge_reliability` (`percent_agreement`, Cohen's kappa, F1)
- Offline unit test suite + opt-in live integration tests via `pytest`

---

## Project Structure

```text
Multi-Agent-Evaluation/
│
├── main.py
├── pyproject.toml
├── uv.lock
├── .python-version
├── .gitignore
├── README.md
│
├── pdfs/
│   ├── IPCC_AR6_SYR_SPM.pdf
│   └── IPCC_AR6_SYR_LongerReport.pdf
│
├── src/
│   └── essay_agent/
│       ├── agents/
│       │   ├── work_agent.py
│       │   └── review_agent.py
│       │
│       ├── ai_eval/
│       │   ├── _intent_resolution.py
│       │   ├── benchmark.py
│       │   ├── metrics.py
│       │   └── tasks.py
│       │
│       ├── configs/
│       │   ├── app_config.py
│       │   └── logging_config.py
│       │
│       ├── graph/
│       │   ├── multi_agent_graph.py
│       │   ├── run_graph.py
│       │   └── evaluation.py
│       │
│       ├── llm/
│       │   └── llm_proxy.py
│       │
│       ├── tools/
│       │   ├── document_tools.py
│       │   ├── news_tools.py
│       │   └── critic_tools.py
│       │
│       └── settings.yaml
│
└── tests/
    ├── conftest.py
    ├── test_evaluate_intent_resolution.py
    ├── test_metrics_and_benchmark.py
    ├── test_tools_and_config.py
    └── test_trajectory_evaluations.py
```

---

## Requirements

- Python **3.13–3.14**
- [`uv`](https://github.com/astral-sh/uv)
- At least one model backend:
  - Google Gemini API key (`GOOGLE_API_KEY`)
  - Local [Ollama](https://ollama.com/) server (`http://localhost:11434/v1`)
  - NVIDIA NIM API key (`NVIDIA_API_KEY`)

---

## Installation

### Clone & Configure the API Key

```bash
git clone https://github.com/HemanthMuthyamDevareddy/Multi-Agent-Evaluation.git
cd Multi-Agent-Evaluation
```

Create a `.env` file in the project root:

```env
GOOGLE_API_KEY=your_google_api_key_here
# Optional: NVIDIA NIM (https://integrate.api.nvidia.com/v1)
# NVIDIA_API_KEY=your_nvidia_api_key_here
# Optional: Custom Ollama endpoint
# OLLAMA_BASE_URL=http://localhost:11434/v1
```

> Keep `.env` private and never commit it to version control.

### Install Dependencies

```bash
uv sync --python 3.13
```

---

## Usage

### Run the Evaluation Pipeline

```bash
uv run python main.py
```

### Run Offline Unit Tests (Default)

```bash
uv run pytest
```

### Run Live Integration Tests (Calls Gemini & GoogleNews)

```bash
uv run pytest -m integration
```

---

## Evaluation

The framework evaluates each test prompt once and inspects that single execution across two complementary layers:

1. **Trajectory Evaluation** (`agentevals`)
2. **Intent Resolution Evaluation** (`IntentResolutionEvaluator`)

### Trajectory Evaluation

| Metric | Description |
|---|---|
| **Unordered Match** | Checks whether actual and reference trajectories contain the exact same tool calls regardless of order |
| **Subset Match** | Checks whether all tool calls in the actual trajectory are contained within the reference trajectory (`actual ⊆ reference`) |
| **Superset Match** | Checks whether the actual trajectory contains at least all tool calls in the reference trajectory (`actual ⊇ reference`) |
| **Unordered + Overrides** | Performs unordered matching with custom per-tool argument comparison rules |

### Intent Resolution

Intent resolution uses an LLM judge (structured Pydantic output with regex plain-text fallback) scored from **1 to 5**:

| Score | Interpretation |
|---:|---|
| **1** | Response completely unrelated to user intent |
| **2** | Response minimally relates to user intent |
| **3** | Partially addresses the user intent with missing details |
| **4** | Mostly addresses the user intent with minor gaps |
| **5** | Directly addresses and fully resolves the user's intent |

Default threshold (configured in `src/essay_agent/settings.yaml`):

```text
score >= 3 → "pass"
score <  3 → "fail"
```

### Benchmark Suite & Composite Metrics

The `src/essay_agent/ai_eval/` package provides a 20-task benchmark (`BENCHMARK_TASKS` in `tasks.py`) across 7 categories (`general_qa`, `news`, `news_review`, `pdf_qa`, `pdf_review`, `boundary_refusal`, `boundary_missing`) with:

- **Composite Task Success (`compute_task_success`):** Passes only when `intent_result == "pass"`, `final_response` is non-empty, and `unordered_with_overrides` trajectory match is `True`.
- **Self-Enhancement Bias (`evaluate_cross_model_and_self_bias`):** Compares self-judged vs. cross-model-judged runs (`pass_rate_gap_pct`, `agreement_gap_pct`, `mean_score_bias`, `within_threshold` against `max_gap_pct = 5.0`).
- **Judge Reliability (`validate_judge_against_human_labels`):** Computes `percent_agreement`, Cohen's kappa (`cohens_kappa`), precision, recall, and `f1_score` against human ground-truth labels.

---

## Benchmark Results

Run on 2026-12-04 on the 20-task benchmark suite (`BENCHMARK_TASKS`).

### Models used

| Role | Model |
|---|---|
| Agent (supervisor, workers, reviewer) | `nvidia:thinkingmachines/inkling-2-small` |
| Judge for task success (self-judge) | `nvidia:thinkingmachines/inkling-2-small` |
| Cross-judge for self-enhancement bias | `google_genai:gemini-3.5-flash-lite` |

### Task success

| Metric | Value |
|---|---|
| Tasks | 20 |
| Task success rate | 0.9 (18/20) |
| Mean intent score (1–5) | 4.6 |
| Intent pass rate | 0.95 |
| Trajectory match rate | 0.9 (18/20) |

| Category | Passed |
|---|---|
| `general_qa` | 4/4 |
| `news` | 4/4 |
| `news_review` | 3/4 |
| `pdf_qa` | 4/4 |
| `pdf_review` | 1/2 |
| `boundary_refusal` | 1/1 |
| `boundary_missing` | 1/1 |

Failures: T12 (correct answer, but the news tool was called twice, so the trajectory did not match) and T18 (the long-PDF review task never completed: provider HTTP 429 rate limits and connection errors. It is counted as a failure, because the task needs more API calls than the provider allowed).

### Self-enhancement bias

The cross-judge scored the same saved agent answers that the self-judge scored (T18 has no answer, so n = 19).

| Metric | Value |
|---|---|
| n | 19 |
| Self-judge pass rate | 1.0 |
| Cross-judge pass rate | 1.0 |
| `pass_rate_gap_pct` | 0.0 |
| `agreement_gap_pct` | 0.0 |
| `mean_score_bias` (self minus cross) | -0.1579 |

Both judges passed every answer, so this set cannot show a pass/fail bias.

### Judge reliability against human labels

The 19 answered tasks were labelled pass/fail by a human, blind to the judge verdicts.

| Metric | Value |
|---|---|
| N human labels | 19 |
| Percent agreement | 89.4737 |
| Cohen's kappa | 0.0 |
| Precision | 0.8947 |
| Recall | 1.0 |
| F1 | 0.9444 |
| Confusion matrix | tp 17, tn 0, fp 2, fn 0 |

The judge passed all 19 answers, including the 2 the human labelled as failures (T15, T17), so its agreement is no better than chance (kappa 0.0).

Cohen's kappa measures agreement beyond chance: 1.0 is perfect agreement, 0.0 is no better than chance, below 0 is worse than chance. Percent agreement alone is misleading here: a judge that always answers "pass" would also agree on 17 of 19 tasks (89%), because 17 of 19 answers were good. Kappa removes that free agreement. With only 2 failures in the set, kappa is very sensitive: catching 1 of the 2 would have raised it to about 0.64.

---

## Configuration

Settings live in `src/essay_agent/settings.yaml`:
- `llm.primary_model`: Primary chat model (`google_genai:gemini-4-hydrogen`)
- `llm.backup_models`: Ordered fallback models (`["google_genai:gemini-3.5-flash-lite", "google_genai:gemini-3.6-flash"]`)
- `llm.timeout` / `llm.max_retries`: Request timeout and retry behavior
- `llm.ollama_timeout`, `llm.ollama_num_ctx`, `llm.ollama_reasoning_effort`: Local Ollama runtime defaults
- `llm.nvidia_timeout`, `llm.nvidia_max_retries`, `llm.nvidia_reasoning_effort`, `llm.nvidia_min_interval_seconds`: NVIDIA NIM rate-limit and retry defaults
- `graph.recursion_limit`: Max LangGraph execution steps per run (`16`)
- `evaluation.intent_threshold`: Minimum passing score (default `3`)
- `news.lang`, `news.region`, `news.period`, `news.max_results`: News retrieval defaults
- `documents.allowed_dir`, `documents.chunk_char_limit`, `documents.ollama_chunk_char_limit`: Document sandbox directory and cloud/local chunk sizes

---

## Dependencies

| Package | Purpose |
|---|---|
| `langgraph` | Multi-agent workflow orchestration |
| `langgraph-supervisor` | Supervisor agent architecture |
| `langchain` / `langchain-core` | Agent, message, prompt, and structured output primitives |
| `langchain-google-genai` | Google Gemini integration |
| `langchain-openai` | OpenAI-compatible client for Ollama and NVIDIA NIM |
| `agentevals` | Agent trajectory matching evaluation |
| `GoogleNews` | Fallback news retrieval |
| `pypdf` | PDF text extraction |
| `dynaconf` | Configuration management |
| `python-dotenv` | `.env` file loading |
| `pyyaml` | YAML config loading |
| `pytest` | Automated unit and integration tests |
