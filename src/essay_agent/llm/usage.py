"""Count LLM calls and tokens for every chat-model call made inside a `track_usage()` block.

The tracker is registered as a LangChain configure hook, so it is attached to every run started
in the current context: graph nodes, agent tools that call a model directly (document summary,
review_tool) and judge calls. Nothing has to pass callbacks through by hand.
"""

import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator, Optional
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult
from langchain_core.tracers.context import register_configure_hook

logger = logging.getLogger(__name__)


@dataclass
class ModelUsage:
    calls: int = 0
    errors: int = 0
    retries: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def as_dict(self) -> dict[str, int]:
        return {
            "calls": self.calls,
            "errors": self.errors,
            "retries": self.retries,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }


class UsageTracker(BaseCallbackHandler):
    """Thread-safe per-model counter of chat-model calls, failed calls and tokens."""

    def __init__(self, by_model: Optional[dict[str, ModelUsage]] = None) -> None:
        super().__init__()
        self.by_model: dict[str, ModelUsage] = by_model if by_model is not None else {}
        self._lock = threading.Lock()
        self._run_models: dict[UUID, str] = {}

    # --- helpers -------------------------------------------------------------------
    def _entry(self, model: str) -> ModelUsage:
        if model not in self.by_model:
            self.by_model[model] = ModelUsage()
        return self.by_model[model]

    @staticmethod
    def _model_from_start(serialized: Optional[dict[str, Any]], kwargs: dict[str, Any]) -> str:
        metadata = kwargs.get("metadata") or {}
        params = kwargs.get("invocation_params") or {}
        name = (
            metadata.get("ls_model_name")
            or params.get("model")
            or params.get("model_name")
            or (serialized or {}).get("name")
            or params.get("_type")
        )
        return str(name or "unknown")

    # --- callbacks -----------------------------------------------------------------
    def on_chat_model_start(self, serialized, messages, *, run_id: UUID, **kwargs: Any) -> None:
        with self._lock:
            self._run_models[run_id] = self._model_from_start(serialized, kwargs)

    def on_llm_start(self, serialized, prompts, *, run_id: UUID, **kwargs: Any) -> None:
        with self._lock:
            self._run_models[run_id] = self._model_from_start(serialized, kwargs)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        input_tokens = output_tokens = 0
        reported_model: Optional[str] = None
        for gen_list in response.generations:
            for gen in gen_list:
                message = getattr(gen, "message", None)
                usage = getattr(message, "usage_metadata", None) or {}
                input_tokens += int(usage.get("input_tokens", 0) or 0)
                output_tokens += int(usage.get("output_tokens", 0) or 0)
                meta = getattr(message, "response_metadata", None) or {}
                reported_model = reported_model or meta.get("model_name") or meta.get("model")
        if input_tokens == 0 and output_tokens == 0:
            token_usage = (response.llm_output or {}).get("token_usage") or {}
            input_tokens = int(token_usage.get("prompt_tokens", 0) or 0)
            output_tokens = int(token_usage.get("completion_tokens", 0) or 0)

        with self._lock:
            model = self._run_models.pop(run_id, None) or reported_model or "unknown"
            entry = self._entry(model)
            entry.calls += 1
            entry.input_tokens += input_tokens
            entry.output_tokens += output_tokens

    def record_retry(self, model: str) -> None:
        """Count one wait-and-retry after a transient provider error (HTTP 429/5xx, timeout)."""
        with self._lock:
            self._entry(model).retries += 1

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        with self._lock:
            model = self._run_models.pop(run_id, None) or "unknown"
            self._entry(model).errors += 1

    # --- reporting -----------------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        """Return totals plus a per-model breakdown as plain JSON-safe dicts."""
        with self._lock:
            per_model = {name: usage.as_dict() for name, usage in self.by_model.items()}
        totals = ModelUsage()
        for usage in per_model.values():
            totals.calls += usage["calls"]
            totals.errors += usage["errors"]
            totals.retries += usage["retries"]
            totals.input_tokens += usage["input_tokens"]
            totals.output_tokens += usage["output_tokens"]
        return {**totals.as_dict(), "by_model": per_model}


_usage_tracker_var: ContextVar[Optional[UsageTracker]] = ContextVar("essay_agent_usage_tracker", default=None)
register_configure_hook(_usage_tracker_var, inheritable=True)


def record_retry(model: str) -> None:
    """Count a provider retry on the active tracker, if there is one."""
    tracker = _usage_tracker_var.get()
    if tracker is not None:
        tracker.record_retry(model)


@contextmanager
def track_usage(label: str = "") -> Iterator[UsageTracker]:
    """Count every LLM call made inside the block. Nested blocks count separately; the outer block does not see inner calls."""
    tracker = UsageTracker()
    token = _usage_tracker_var.set(tracker)
    try:
        yield tracker
    finally:
        _usage_tracker_var.reset(token)
        if label:
            snap = tracker.snapshot()
            logger.info(
                "[usage] %s: %d calls (%d errors, %d rate-limit retries), %d input + %d output tokens",
                label, snap["calls"], snap["errors"], snap["retries"], snap["input_tokens"], snap["output_tokens"],
            )


def merge_usage(snapshots: list[dict[str, Any]]) -> dict[str, Any]:
    """Add several `UsageTracker.snapshot()` results together."""
    merged: dict[str, ModelUsage] = {}
    for snap in snapshots:
        for name, usage in (snap or {}).get("by_model", {}).items():
            entry = merged.setdefault(name, ModelUsage())
            entry.calls += usage.get("calls", 0)
            entry.errors += usage.get("errors", 0)
            entry.retries += usage.get("retries", 0)
            entry.input_tokens += usage.get("input_tokens", 0)
            entry.output_tokens += usage.get("output_tokens", 0)
    tracker = UsageTracker(by_model=merged)
    return tracker.snapshot()
