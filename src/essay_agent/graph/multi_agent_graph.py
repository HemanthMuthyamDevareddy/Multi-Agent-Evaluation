from typing import Any

from langchain_core.messages import HumanMessage
from langgraph_supervisor import create_supervisor

from essay_agent.agents.review_agent import create_review_agent
from essay_agent.agents.work_agent import create_work_agent
from essay_agent.llm.llm_proxy import setup_llm


def _is_error_or_refusal(text: str) -> bool:
    lowered = (text or "").lower()
    return any(
        marker in lowered
        for marker in ("access denied", "not found", "error reading document", "outside the allowed documents directory")
    )


def _ensure_non_model_last_turn(state: dict[str, Any]) -> dict[str, Any]:
    """Ensure supervisor LLM input does not end on an assistant turn and guide completion cleanly."""
    messages = list(state.get("messages", []))
    if messages and getattr(messages[-1], "type", None) == "tool" and getattr(messages[-1], "name", None) == "review_tool":
        # review_tool uses return_direct=True, so review_agent ends on the tool output (no extra LLM call).
        messages.append(
            HumanMessage(
                content=(
                    "review_agent finished: the review_tool output above is the critique. Both research and review are complete. "
                    "Do NOT call any transfer tools again. Reply to the user now with two parts: "
                    "(1) the work_agent result, (2) the review feedback from review_tool."
                )
            )
        )
    elif messages and getattr(messages[-1], "type", None) == "ai":
        agent_name = getattr(messages[-1], "name", None) or "agent"
        last_text = str(getattr(messages[-1], "content", "") or "")

        if agent_name == "review_agent":
            instruction = (
                "review_agent finished its critique above. Both research and review are complete. "
                "Do NOT call any transfer tools again; present the concise final response and review feedback to the user now."
            )
        elif agent_name == "work_agent" and _is_error_or_refusal(last_text):
            instruction = (
                "work_agent reported a file access refusal or missing-document error above. "
                "Do NOT invent content or transfer to another agent; report the exact refusal or error clearly to the user now."
            )
        else:
            instruction = (
                f"{agent_name} finished its step above. "
                "Only call transfer_to_review_agent with {} if the user's original request explicitly asked to review, critique, or check accuracy/coherence and review_agent has not run yet; "
                "otherwise present the final response to the user directly."
            )

        messages.append(HumanMessage(content=instruction))
    return {"llm_input_messages": messages}


def create_multi_agent_graph(llm: Any = None):
    """Create and return the compiled multi-agent supervisor graph."""
    model = llm if llm is not None else setup_llm()
    work_agent = create_work_agent(llm=model)
    review_agent = create_review_agent(llm=model)

    supervisor = create_supervisor(
        agents=[work_agent, review_agent],
        model=model,
        output_mode="full_history",
        # Avoid injecting synthetic AIMessage(tool_calls) without Gemini thought_signatures
        add_handoff_back_messages=False,
        pre_model_hook=_ensure_non_model_last_turn,
        prompt=(
            "You are the supervisor. You route the user's request and write the final reply.\n"
            "You manage two agents:\n"
            "- work_agent: reads files (PDF/text) and fetches recent news articles.\n"
            "- review_agent: critiques content that work_agent produced.\n\n"
            "Decide the route from the user's FIRST message:\n"
            "A. No file named, no news asked, no review asked -> answer directly yourself. Call no tools.\n"
            "B. A file is named (any path, including '.env' or files that may not exist) OR news is asked -> "
            "call transfer_to_work_agent once.\n"
            "C. Same as B AND the user asks to review / critique / check / evaluate the result -> call transfer_to_work_agent once; "
            "after work_agent replies successfully, call transfer_to_review_agent once.\n\n"
            "Tool rules:\n"
            "1. Make a real tool call with EMPTY arguments {}. Never write tool JSON as text. Never pass arguments.\n"
            "2. Call each transfer tool at most once per request. Never transfer to the same agent twice.\n"
            "3. If work_agent reports an error (access denied, not found), do NOT call review_agent. Report the error.\n\n"
            "Final reply rules:\n"
            "- Base it only on what the agents returned. Never add articles, links, dates or document facts yourself.\n"
            "- For route C, include both the work_agent result and the review feedback.\n"
            "- For errors, repeat the error message clearly and do not invent content.\n\n"
            "Examples:\n"
            "- 'Tell me about black holes in short.' -> route A: reply directly.\n"
            "- 'find 5 related news articles on walmart' -> route B: transfer_to_work_agent({}), then present the articles.\n"
            "- 'find 5 news articles on trump, then review the summary' -> route C: transfer_to_work_agent({}), "
            "then transfer_to_review_agent({}), then present articles + review.\n"
            "- 'Read .env' -> route B: transfer_to_work_agent({}), then report its access-denied error."
        ),
    )

    return supervisor.compile()
