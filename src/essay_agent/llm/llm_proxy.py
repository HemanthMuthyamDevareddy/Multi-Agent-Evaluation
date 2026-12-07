import json
import logging
import os
import re
import threading
import time
import uuid
from typing import Any, Optional

from langchain.chat_models import init_chat_model
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import Runnable, RunnableBinding
from pydantic import Field, PrivateAttr

from essay_agent.configs.app_config import settings
from essay_agent.llm.usage import record_retry

logger = logging.getLogger(__name__)

_THINKING_OLLAMA_PREFIXES = ("qwen3", "gemma4", "deepseek-r1", "gpt-oss")
_TOOL_CALL_TAG_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


def _extract_bound_tool_schemas(tools: Any) -> dict[str, Optional[set[str]]]:
    """Map bound tool names to their declared top-level parameter names (empty set => zero-arg tool)."""
    schemas: dict[str, Optional[set[str]]] = {}
    if not tools:
        return schemas
    for t in tools:
        if isinstance(t, dict):
            fn = t.get("function") if isinstance(t.get("function"), dict) else t
            name = fn.get("name")
            if not name:
                continue
            params = fn.get("parameters")
            if isinstance(params, dict) and isinstance(params.get("properties"), dict):
                schemas[str(name)] = set(params["properties"].keys())
            else:
                schemas[str(name)] = None
        elif hasattr(t, "name"):
            name = str(getattr(t, "name"))
            args_schema = getattr(t, "args_schema", None)
            if args_schema is not None and hasattr(args_schema, "model_fields"):
                # Exclude LangGraph injected runtime fields (e.g. InjectedState / InjectedToolCallId)
                fields = {
                    fname
                    for fname, finfo in args_schema.model_fields.items()
                    if not any("Injected" in type(meta).__name__ for meta in getattr(finfo, "metadata", ()))
                }
                schemas[name] = fields
            else:
                schemas[name] = None
    return schemas


def _coerce_tool_call_dict(obj: Any, bound_schemas: dict[str, Optional[set[str]]]) -> Optional[dict[str, Any]]:
    if not isinstance(obj, dict):
        return None
    name = obj.get("name")
    if not isinstance(name, str) or name not in bound_schemas:
        return None
    raw_args = obj.get("arguments", obj.get("args", {}))
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError:
            return None
    if not isinstance(raw_args, dict):
        raw_args = {}
    allowed = bound_schemas.get(name)
    if allowed == set():
        raw_args = {}
    return {
        "name": name,
        "args": raw_args,
        "id": f"call_text_{uuid.uuid4().hex[:12]}",
        "type": "tool_call",
    }


def _parse_textual_tool_calls(text: str, bound_schemas: dict[str, Optional[set[str]]]) -> list[dict[str, Any]]:
    """Recover tool calls when a local model emits <tool_call> blocks or bare JSON matching a bound tool."""
    cleaned = (text or "").strip()
    if not cleaned or not bound_schemas:
        return []

    candidates: list[str] = _TOOL_CALL_TAG_RE.findall(cleaned)
    if not candidates:
        fenced = _CODE_FENCE_RE.match(cleaned)
        body = fenced.group(1).strip() if fenced else cleaned
        if body.startswith("{") or body.startswith("["):
            candidates = [body]

    parsed_calls: list[dict[str, Any]] = []
    for raw in candidates:
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            continue
        items = decoded if isinstance(decoded, list) else [decoded]
        for item in items:
            coerced = _coerce_tool_call_dict(item, bound_schemas)
            if coerced is not None:
                parsed_calls.append(coerced)
    return parsed_calls


def normalize_ai_tool_calls(message: AIMessage, bound_schemas: dict[str, Optional[set[str]]]) -> AIMessage:
    """Normalize zero-arg handoff tool arguments and recover textual tool calls if tools were bound."""
    if not bound_schemas:
        return message

    if message.tool_calls:
        changed = False
        sanitized: list[dict[str, Any]] = []
        for tc in message.tool_calls:
            tc_copy = dict(tc)
            name = tc_copy.get("name")
            if name in bound_schemas and bound_schemas[name] == set() and tc_copy.get("args"):
                tc_copy["args"] = {}
                changed = True
            sanitized.append(tc_copy)
        if not changed:
            return message
        return message.model_copy(update={"tool_calls": sanitized})

    text = extract_text_content(message)
    recovered = _parse_textual_tool_calls(text, bound_schemas)
    if not recovered:
        return message
    return message.model_copy(update={"content": "", "tool_calls": recovered})


_SHARED_THROTTLE_LOCK = threading.Lock()
_SHARED_THROTTLE_NEXT_SLOT: dict[str, float] = {}


_TRANSIENT_EXC_NAMES = {"APIConnectionError", "APITimeoutError", "ConnectError", "ReadTimeout", "ConnectTimeout"}


def _is_transient_provider_error(exc: BaseException) -> bool:
    """HTTP 429/5xx, or a connection/timeout failure (exception name checked to avoid a hard openai import)."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and (status == 429 or status >= 500):
        return True
    return any(type(e).__name__ in _TRANSIENT_EXC_NAMES for e in (exc, exc.__cause__, exc.__context__) if e)


_SHARED_THROTTLE_STARTS: dict[str, list[float]] = {}


def _shared_throttle(key: str, min_interval_seconds: float) -> None:
    """Reserve the next request slot for `key`; slots are at least `min_interval_seconds` apart."""
    with _SHARED_THROTTLE_LOCK:
        now = time.monotonic()
        slot = max(now, _SHARED_THROTTLE_NEXT_SLOT.get(key, 0.0))
        _SHARED_THROTTLE_NEXT_SLOT[key] = slot + min_interval_seconds
        _SHARED_THROTTLE_STARTS.setdefault(key, []).append(slot)
    wait = slot - time.monotonic()
    if wait > 0:
        time.sleep(wait)


def throttle_stats(key: str = "nvidia", window_seconds: float = 60.0) -> dict[str, Any]:
    """Requests started through the shared throttle for `key`, and the most started in any `window_seconds` window."""
    with _SHARED_THROTTLE_LOCK:
        starts = sorted(_SHARED_THROTTLE_STARTS.get(key, []))
    peak = 0
    left = 0
    for right, ts in enumerate(starts):
        while ts - starts[left] >= window_seconds:
            left += 1
        peak = max(peak, right - left + 1)
    return {"key": key, "requests": len(starts), f"peak_per_{int(window_seconds)}s": peak}


class ToolCallNormalizingChatModel(BaseChatModel):
    """Wrapper around local/OpenAI-compatible models that recovers textual tool calls, strips invalid handoff args, and throttles requests."""

    inner: BaseChatModel
    min_interval_seconds: float = 0.0
    # Some OpenAI-compatible endpoints (e.g. NVIDIA-hosted thinkingmachines/inkling-2-small) reject
    # any message carrying a `name` field with HTTP 400. langgraph-supervisor sets `name` on agent
    # messages, so this drops it from outgoing copies; the graph state itself is not changed.
    strip_message_names: bool = False
    # When set, all instances with the same key share one thread-safe throttle, so the
    # interval holds across agent/judge instances and parallel benchmark workers.
    rate_limit_key: Optional[str] = None
    # Extra waits (seconds) after a transient provider error (HTTP 429/5xx, connection loss, timeout)
    # that survived the client's own quick retries. NVIDIA's per-model limits send no Retry-After
    # header and a dropped network outlasts the client's few-second backoff, so longer waits are needed.
    rate_limit_backoff_seconds: tuple[float, ...] = ()
    _last_request_ts: float = PrivateAttr(default=0.0)

    def _prepare_messages(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        if not self.strip_message_names:
            return messages
        return [m.model_copy(update={"name": None}) if getattr(m, "name", None) else m for m in messages]

    def _respect_rate_limit(self) -> None:
        if self.min_interval_seconds <= 0:
            return
        if self.rate_limit_key:
            _shared_throttle(self.rate_limit_key, self.min_interval_seconds)
            return
        now = time.monotonic()
        wait = self.min_interval_seconds - (now - self._last_request_ts)
        if wait > 0:
            time.sleep(wait)
        self._last_request_ts = time.monotonic()

    @property
    def _llm_type(self) -> str:
        return f"tool_norm({self.inner._llm_type})"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return self.inner._identifying_params

    @property
    def model_name(self) -> str:
        return str(getattr(self.inner, "model_name", None) or getattr(self.inner, "model", ""))

    @property
    def model(self) -> str:
        return self.model_name

    def _normalize_result(self, result: ChatResult, kwargs: dict[str, Any]) -> ChatResult:
        bound_schemas = _extract_bound_tool_schemas(kwargs.get("tools"))
        if not bound_schemas:
            return result
        new_gens: list[ChatGeneration] = []
        changed = False
        for gen in result.generations:
            if isinstance(gen.message, AIMessage):
                norm_msg = normalize_ai_tool_calls(gen.message, bound_schemas)
                if norm_msg is not gen.message:
                    changed = True
                    new_gens.append(ChatGeneration(message=norm_msg, generation_info=gen.generation_info))
                    continue
            new_gens.append(gen)
        if not changed:
            return result
        return ChatResult(generations=new_gens, llm_output=result.llm_output)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        prepared = self._prepare_messages(messages)
        for wait in (*self.rate_limit_backoff_seconds, None):
            self._respect_rate_limit()
            try:
                result = self.inner._generate(prepared, stop=stop, run_manager=run_manager, **kwargs)
                break
            except Exception as exc:
                if wait is None or not _is_transient_provider_error(exc):
                    raise
                logger.warning(
                    "Transient provider error from %s (%s); waiting %ss before retrying",
                    self.model_name, type(exc).__name__, wait,
                )
                record_retry(self.model_name)
                time.sleep(wait)
        return self._normalize_result(result, kwargs)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        self._respect_rate_limit()
        result = await self.inner._agenerate(
            self._prepare_messages(messages), stop=stop, run_manager=run_manager, **kwargs
        )
        return self._normalize_result(result, kwargs)

    def bind_tools(
        self,
        tools: Any,
        *,
        tool_choice: Optional[Any] = None,
        **kwargs: Any,
    ) -> Runnable[Any, BaseMessage]:
        bind_kwargs = dict(kwargs)
        if tool_choice is not None:
            bind_kwargs["tool_choice"] = tool_choice
        inner_bound = self.inner.bind_tools(tools, **bind_kwargs)
        bound_kwargs = inner_bound.kwargs if isinstance(inner_bound, RunnableBinding) else {}
        return self.bind(**bound_kwargs)

    def with_structured_output(
        self,
        schema: Any,
        **kwargs: Any,
    ) -> Runnable[Any, Any]:
        # Use the generic tool-calling implementation on this wrapper (not inner.with_structured_output)
        # so judge calls go through the same throttle, 429 backoff and textual tool-call recovery
        # as agent calls. Calling the inner model directly would skip the shared NVIDIA rate limit.
        return BaseChatModel.with_structured_output(self, schema, **kwargs)


def is_nvidia_chat_model(model: Any) -> bool:
    """Return True if the model (or FallbackChatModel primary) targets the NVIDIA NIM endpoint."""
    if isinstance(model, FallbackChatModel):
        return is_nvidia_chat_model(model.primary)
    if isinstance(model, ToolCallNormalizingChatModel):
        return is_nvidia_chat_model(model.inner)
    base_url = str(getattr(model, "openai_api_base", "") or getattr(model, "base_url", "") or "").lower()
    return "integrate.api.nvidia.com" in base_url or base_url == os.getenv("NVIDIA_BASE_URL", "\0").lower()


def long_output_call_kwargs(model: Any, max_tokens_setting: str = "llm.long_output_max_tokens") -> dict[str, Any]:
    """Extra invoke() kwargs for calls that must write long text (document notes, summaries, reviews).

    NVIDIA reasoning models (e.g. Nemotron 3.5) can spend the whole max_tokens budget on hidden reasoning
    and return empty content (finish_reason=length, reasoning_tokens == completion_tokens). These calls
    need no reasoning, so it is switched off and the output budget is raised.
    """
    if not is_nvidia_chat_model(model):
        return {}
    return {
        "reasoning_effort": str(settings.get("llm.long_output_reasoning_effort", "none")),
        "max_tokens": int(settings.get(max_tokens_setting, 8192)),
    }


def is_local_chat_model(model: Any) -> bool:
    """Return True if the model (or FallbackChatModel primary) targets a local Ollama endpoint."""
    if model is None:
        return False
    if isinstance(model, FallbackChatModel):
        return is_local_chat_model(model.primary)
    if isinstance(model, ToolCallNormalizingChatModel):
        # NVIDIA NIM models use this wrapper too; only the endpoint tells local from hosted.
        return is_local_chat_model(model.inner)
    base_url = str(getattr(model, "openai_api_base", "") or getattr(model, "base_url", "") or "").lower()
    return "localhost:11434" in base_url or "127.0.0.1:11434" in base_url


def extract_text_content(message_or_content: Any) -> str:
    """Normalize a LangChain message, content block list, or string into plain text."""
    if message_or_content is None:
        return ""
    content = getattr(message_or_content, "content", message_or_content)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if "text" in block:
                    parts.append(str(block["text"]))
                elif "content" in block:
                    parts.append(str(block["content"]))
            elif isinstance(block, str):
                parts.append(block)
            else:
                parts.append(str(block))
        return "".join(parts)
    return str(content)


class FallbackChatModel(BaseChatModel):
    """Chat model wrapper that transparently falls back to backup chat models on errors."""

    primary: BaseChatModel
    backups: list[BaseChatModel] = Field(default_factory=list)
    cooldown_seconds: float = 60.0
    _bound_tool_args: Optional[tuple[Any, dict[str, Any]]] = PrivateAttr(default=None)
    _cooldown_state: dict[str, float] = PrivateAttr(default_factory=dict)

    @property
    def _llm_type(self) -> str:
        return f"fallback({self.primary._llm_type})"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {
            "primary": self.primary._identifying_params,
            "backups": [b._identifying_params for b in self.backups],
        }

    def _model_key(self, model: BaseChatModel) -> str:
        return str(getattr(model, "model", None) or getattr(model, "model_name", None) or id(model))

    def _prepare_call_kwargs(
        self,
        model: BaseChatModel,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        call_kwargs = dict(kwargs)
        if model is not self.primary and self._bound_tool_args is not None:
            tools, tool_kwargs = self._bound_tool_args
            bound = model.bind_tools(tools, **tool_kwargs)
            if isinstance(bound, RunnableBinding):
                call_kwargs.update(bound.kwargs)
        return call_kwargs

    def _candidate_models(self) -> list[BaseChatModel]:
        all_models = [self.primary, *self.backups]
        now = time.monotonic()
        active = [m for m in all_models if now >= self._cooldown_state.get(self._model_key(m), 0.0)]
        return active if active else all_models

    def _record_model_failure(self, model: BaseChatModel, exc: Exception) -> None:
        if not self.backups:
            return
        msg = str(exc)
        if "429" in msg or "RESOURCE_EXHAUSTED" in msg or "503" in msg or "UNAVAILABLE" in msg or "ReadTimeout" in type(exc).__name__:
            self._cooldown_state[self._model_key(model)] = time.monotonic() + self.cooldown_seconds

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        models = self._candidate_models()
        last_exc: Optional[Exception] = None
        for idx, model in enumerate(models):
            try:
                call_kwargs = self._prepare_call_kwargs(model, kwargs)
                return model._generate(messages, stop=stop, run_manager=run_manager, **call_kwargs)
            except Exception as exc:
                last_exc = exc
                self._record_model_failure(model, exc)
                logger.warning(
                    "Model %s failed (%s: %s); %s",
                    getattr(model, "model", type(model).__name__),
                    type(exc).__name__,
                    exc,
                    "trying backup model..." if idx < len(models) - 1 else "no backups left.",
                )
        assert last_exc is not None
        raise last_exc

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[AsyncCallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        models = self._candidate_models()
        last_exc: Optional[Exception] = None
        for idx, model in enumerate(models):
            try:
                call_kwargs = self._prepare_call_kwargs(model, kwargs)
                return await model._agenerate(messages, stop=stop, run_manager=run_manager, **call_kwargs)
            except Exception as exc:
                last_exc = exc
                self._record_model_failure(model, exc)
                logger.warning(
                    "Async model %s failed (%s: %s); %s",
                    getattr(model, "model", type(model).__name__),
                    type(exc).__name__,
                    exc,
                    "trying backup model..." if idx < len(models) - 1 else "no backups left.",
                )
        assert last_exc is not None
        raise last_exc

    def bind_tools(
        self,
        tools: Any,
        *,
        tool_choice: Optional[Any] = None,
        **kwargs: Any,
    ) -> Runnable[Any, BaseMessage]:
        bind_kwargs = dict(kwargs)
        if tool_choice is not None:
            bind_kwargs["tool_choice"] = tool_choice
        primary_bound = self.primary.bind_tools(tools, **bind_kwargs)
        bound_kwargs = primary_bound.kwargs if isinstance(primary_bound, RunnableBinding) else {}
        clone = self.model_copy()
        clone._bound_tool_args = (tools, bind_kwargs)
        return clone.bind(**bound_kwargs)

    def with_structured_output(
        self,
        schema: Any,
        **kwargs: Any,
    ) -> Runnable[Any, Any]:
        primary_chain = self.primary.with_structured_output(schema, **kwargs)
        if not self.backups:
            return primary_chain
        backup_chains = [b.with_structured_output(schema, **kwargs) for b in self.backups]
        return primary_chain.with_fallbacks(backup_chains)


def _is_google_model(model_name: str) -> bool:
    lowered = model_name.strip().lower()
    return lowered.startswith("google_genai:") or (":" not in lowered and lowered.startswith("gemini"))


def _is_nvidia_model(model_name: str) -> bool:
    return model_name.strip().lower().startswith("nvidia:")


def _import_chat_openai() -> Any:
    try:
        from langchain_openai import ChatOpenAI
    except ImportError as exc:
        raise ImportError(
            "langchain-openai is required for 'ollama:' and 'nvidia:' models (install it or pass a ChatModel instance directly)."
        ) from exc
    return ChatOpenAI


def _create_single_chat_model(model_name: str, *, max_retries_override: Optional[int] = None) -> BaseChatModel:
    """Instantiate a single LangChain chat model from configured defaults."""
    timeout = settings.get("llm.timeout", 25)
    max_retries = (
        max_retries_override
        if max_retries_override is not None
        else int(settings.get("llm.max_retries", 1))
    )
    temperature = settings.get("llm.temperature", None)

    if model_name.startswith("ollama:"):
        ollama_model = model_name.split(":", 1)[1].strip()
        if not ollama_model:
            raise ValueError(f"Invalid Ollama model specification: {model_name!r}")
        ChatOpenAI = _import_chat_openai()

        ollama_timeout = float(settings.get("llm.ollama_timeout", max(float(timeout), 120.0)))
        ollama_num_ctx = settings.get("llm.ollama_num_ctx", 8192)
        ollama_reasoning = settings.get("llm.ollama_reasoning_effort", None)
        ollama_kwargs: dict[str, Any] = {
            "model": ollama_model,
            "base_url": os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
            "api_key": os.getenv("OLLAMA_API_KEY", "ollama"),
            "timeout": ollama_timeout,
            "max_retries": max_retries,
        }
        if temperature is not None:
            ollama_kwargs["temperature"] = float(temperature)
        if ollama_num_ctx is not None:
            ollama_kwargs["extra_body"] = {"options": {"num_ctx": int(ollama_num_ctx)}}
        if ollama_reasoning is not None and any(
            ollama_model.lower().startswith(prefix) for prefix in _THINKING_OLLAMA_PREFIXES
        ):
            ollama_kwargs["reasoning_effort"] = str(ollama_reasoning)
        return ToolCallNormalizingChatModel(inner=ChatOpenAI(**ollama_kwargs))

    if _is_nvidia_model(model_name):
        nvidia_model = model_name.split(":", 1)[1].strip()
        if not nvidia_model:
            raise ValueError(f"Invalid NVIDIA NIM model specification: {model_name!r}")
        nvidia_key = os.getenv("NVIDIA_API_KEY") or os.getenv("NGC_API_KEY")
        if not nvidia_key or not nvidia_key.strip():
            raise EnvironmentError(
                "NVIDIA_API_KEY is not set. Add it to .env or the environment before calling setup_llm()."
            )
        ChatOpenAI = _import_chat_openai()
        nvidia_timeout = float(settings.get("llm.nvidia_timeout", max(float(timeout), 180.0)))
        nvidia_retries = (
            max_retries_override
            if max_retries_override is not None
            else int(settings.get("llm.nvidia_max_retries", max(max_retries, 3)))
        )
        nvidia_min_interval = float(settings.get("llm.nvidia_min_interval_seconds", 1.6))
        nvidia_reasoning = settings.get("llm.nvidia_reasoning_effort", "low")
        nvidia_kwargs: dict[str, Any] = {
            "model": nvidia_model,
            "base_url": os.getenv("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1"),
            "api_key": nvidia_key,
            "timeout": nvidia_timeout,
            "max_retries": nvidia_retries,
        }
        if temperature is not None:
            nvidia_kwargs["temperature"] = float(temperature)
        nvidia_max_tokens = settings.get("llm.nvidia_max_tokens", 4096)
        if nvidia_max_tokens is not None:
            nvidia_kwargs["max_tokens"] = int(nvidia_max_tokens)
        if nvidia_reasoning is not None and str(nvidia_reasoning).lower() != "none":
            nvidia_kwargs["reasoning_effort"] = str(nvidia_reasoning)
        return ToolCallNormalizingChatModel(
            inner=ChatOpenAI(**nvidia_kwargs),
            min_interval_seconds=nvidia_min_interval,
            strip_message_names=bool(settings.get("llm.nvidia_strip_message_names", True)),
            rate_limit_key="nvidia",
            rate_limit_backoff_seconds=tuple(
                float(s) for s in settings.get("llm.nvidia_429_backoff_seconds", [60, 120, 240, 480])
            ),
        )

    kwargs: dict[str, Any] = {
        "max_retries": max_retries,
        "timeout": timeout,
    }
    # Gemini 3.5+ / Gemini 4 models emit warnings or ignore temperature=0 when fixed sampling applies;
    # keep temperature configurable when explicitly set on older models.
    if temperature is not None and "3.5" not in model_name and "gemini-4" not in model_name:
        kwargs["temperature"] = float(temperature)
    return init_chat_model(model=model_name, **kwargs)


def setup_llm(
    primary_model: Optional[str] = None,
    backup_models: Optional[list[str]] = None,
) -> BaseChatModel:
    """Create the configured chat model (defaulting to gemini-4-hydrogen with backup fallback)."""
    primary_name = primary_model or str(settings.get("llm.primary_model", "google_genai:gemini-4-hydrogen"))
    if backup_models is None:
        configured_backups = settings.get("llm.backup_models", ["google_genai:gemini-3.5-flash-lite"])
        backup_names = [str(m) for m in configured_backups] if configured_backups else []
    else:
        backup_names = list(backup_models)

    filtered_backups = [name for name in backup_names if name and name != primary_name]
    all_models = [primary_name, *filtered_backups]
    if any(_is_google_model(name) for name in all_models):
        api_key = os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")
        if not api_key or not api_key.strip():
            raise EnvironmentError(
                "GOOGLE_API_KEY (or GEMINI_API_KEY) is not set. Add it to .env or the environment before calling setup_llm()."
            )
    if any(_is_nvidia_model(name) for name in all_models):
        nv_key = os.getenv("NVIDIA_API_KEY") or os.getenv("NGC_API_KEY")
        if not nv_key or not nv_key.strip():
            raise EnvironmentError(
                "NVIDIA_API_KEY is not set. Add it to .env or the environment before calling setup_llm()."
            )

    primary = _create_single_chat_model(
        primary_name,
        max_retries_override=0 if filtered_backups else None,
    )
    backups = [_create_single_chat_model(name) for name in filtered_backups]

    if not backups:
        return primary
    return FallbackChatModel(primary=primary, backups=backups)
