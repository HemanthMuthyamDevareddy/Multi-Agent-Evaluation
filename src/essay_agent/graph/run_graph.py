import json
from typing import Any, Optional

from langchain_core.messages import BaseMessage, HumanMessage, convert_to_openai_messages

from essay_agent.configs.app_config import settings
from essay_agent.graph.multi_agent_graph import create_multi_agent_graph
from essay_agent.llm.llm_proxy import extract_text_content

_DEFAULT_GRAPH: Any = None


def get_default_graph() -> Any:
    """Lazily compile and cache the default multi-agent graph."""
    global _DEFAULT_GRAPH
    if _DEFAULT_GRAPH is None:
        _DEFAULT_GRAPH = create_multi_agent_graph()
    return _DEFAULT_GRAPH


def reset_default_graph() -> None:
    """Clear the cached graph (useful in tests or after configuration changes)."""
    global _DEFAULT_GRAPH
    _DEFAULT_GRAPH = None


def _message_signature(msg: Any) -> tuple[Any, ...]:
    if isinstance(msg, dict):
        return (
            msg.get("role"),
            msg.get("name"),
            extract_text_content(msg.get("content", "")),
            json.dumps(msg.get("tool_calls", []), sort_keys=True, default=str),
            msg.get("tool_call_id"),
        )
    return (
        getattr(msg, "type", type(msg).__name__),
        getattr(msg, "name", None),
        extract_text_content(msg),
        json.dumps(getattr(msg, "tool_calls", []) or [], sort_keys=True, default=str),
        getattr(msg, "tool_call_id", None),
    )


def deduplicate_messages(messages: list[Any]) -> list[Any]:
    """Deduplicate messages preserving order, using message id first and structural signature otherwise."""
    unique: list[Any] = []
    seen_ids: set[str] = set()
    seen_sigs: set[tuple[Any, ...]] = set()

    for msg in messages:
        msg_id = msg.get("id") if isinstance(msg, dict) else getattr(msg, "id", None)
        if msg_id is not None:
            key = str(msg_id)
            if key in seen_ids:
                continue
            seen_ids.add(key)
            unique.append(msg)
        else:
            sig = _message_signature(msg)
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            unique.append(msg)

    return unique


def _manual_to_openai_message(msg: Any) -> Optional[dict[str, Any]]:
    """Fallback conversion for a single LangChain or dict message into OpenAI chat format."""
    if isinstance(msg, dict):
        out = dict(msg)
        out["content"] = extract_text_content(out.get("content", ""))
        return out

    if not hasattr(msg, "type"):
        return None

    role_mapping = {
        "human": "user",
        "ai": "assistant",
        "system": "system",
        "tool": "tool",
    }
    role = role_mapping.get(msg.type, "user")
    openai_msg: dict[str, Any] = {
        "role": role,
        "content": extract_text_content(msg),
    }

    if getattr(msg, "name", None):
        openai_msg["name"] = msg.name

    raw_tool_calls = getattr(msg, "tool_calls", None)
    if raw_tool_calls:
        formatted_tool_calls: list[dict[str, Any]] = []
        for tc in raw_tool_calls:
            if isinstance(tc, dict):
                if "function" in tc:
                    formatted_tool_calls.append(tc)
                else:
                    formatted_tool_calls.append(
                        {
                            "type": "function",
                            "id": tc.get("id", "unknown"),
                            "function": {
                                "name": tc.get("name", "unknown_tool"),
                                "arguments": json.dumps(tc.get("args", tc.get("arguments", {}))),
                            },
                        }
                    )
            else:
                formatted_tool_calls.append(
                    {
                        "type": "function",
                        "id": getattr(tc, "id", "unknown"),
                        "function": {
                            "name": getattr(tc, "name", "unknown_tool"),
                            "arguments": json.dumps(getattr(tc, "args", {})),
                        },
                    }
                )
        openai_msg["tool_calls"] = formatted_tool_calls

    if getattr(msg, "tool_call_id", None):
        openai_msg["tool_call_id"] = msg.tool_call_id

    return openai_msg


def messages_to_openai_trajectory(messages: list[Any]) -> list[dict[str, Any]]:
    """Deduplicate raw messages and convert them to OpenAI trajectory dicts."""
    unique_messages = deduplicate_messages(messages)
    if not unique_messages:
        return []

    if all(isinstance(m, dict) for m in unique_messages):
        return [_manual_to_openai_message(m) for m in unique_messages if m is not None]

    try:
        converted = convert_to_openai_messages(unique_messages)
        for item in converted:
            if isinstance(item, dict) and isinstance(item.get("content"), list):
                item["content"] = extract_text_content(item["content"])
        return converted
    except Exception:
        outputs: list[dict[str, Any]] = []
        for msg in unique_messages:
            converted = _manual_to_openai_message(msg)
            if converted is not None:
                outputs.append(converted)
        return outputs


def extract_final_assistant_response(messages: list[Any]) -> str:
    """Extract the final non-empty assistant response text from messages or OpenAI dicts."""
    if not messages:
        return ""

    def _is_assistant(msg: Any) -> bool:
        if isinstance(msg, dict):
            return msg.get("role") == "assistant"
        return getattr(msg, "type", None) == "ai"

    def _has_tool_calls(msg: Any) -> bool:
        if isinstance(msg, dict):
            return bool(msg.get("tool_calls"))
        return bool(getattr(msg, "tool_calls", None))

    for msg in reversed(messages):
        if _is_assistant(msg) and not _has_tool_calls(msg):
            text = extract_text_content(msg).strip()
            if text and text != "Transferring back to supervisor":
                return text

    for msg in reversed(messages):
        if _is_assistant(msg):
            text = extract_text_content(msg).strip()
            if text and text != "Transferring back to supervisor":
                return text

    return ""


def run_multi_agent_workflow(
    user_message: str,
    graph: Any = None,
    recursion_limit: Optional[int] = None,
) -> dict[str, Any]:
    """Execute the multi-agent workflow once and return structured messages, trajectory, and response."""
    compiled = graph if graph is not None else get_default_graph()
    effective_limit = int(
        recursion_limit if recursion_limit is not None else settings.get("graph.recursion_limit", 16)
    )
    final_state = compiled.invoke(
        {"messages": [HumanMessage(content=user_message)]},
        config={"recursion_limit": effective_limit},
    )
    raw_messages = final_state.get("messages", []) if isinstance(final_state, dict) else []
    openai_messages = messages_to_openai_trajectory(raw_messages)
    final_response = extract_final_assistant_response(raw_messages)
    return {
        "messages": raw_messages,
        "openai_messages": openai_messages,
        "final_response": final_response,
        "raw_state": final_state,
    }


def run_multi_agent_workflow_silent(
    user_message: str,
    graph: Any = None,
    recursion_limit: Optional[int] = None,
) -> list[Any]:
    """Stream the workflow with subgraph updates and return raw chunks."""
    compiled = graph if graph is not None else get_default_graph()
    effective_limit = int(
        recursion_limit if recursion_limit is not None else settings.get("graph.recursion_limit", 16)
    )
    return list(
        compiled.stream(
            {"messages": [HumanMessage(content=user_message)]},
            config={"recursion_limit": effective_limit},
            subgraphs=True,
            stream_mode="updates",
        )
    )
