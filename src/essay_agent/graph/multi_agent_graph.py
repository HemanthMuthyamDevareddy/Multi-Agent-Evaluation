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
    if messages and getattr(messages[-1], "type", None) == "ai":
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
            "You manage two specialist agents: work_agent and review_agent.\n"
            "- work_agent: reads PDFs/documents and fetches recent news articles.\n"
            "- review_agent: critiques and evaluates generated content using review_tool.\n\n"
            "CRITICAL TOOL RULES:\n"
            "1. Whenever you delegate, invoke the actual tool call (transfer_to_work_agent or transfer_to_review_agent) with EMPTY arguments `{}`. Never write raw JSON in plain text and never pass extra arguments.\n"
            "2. For general-knowledge questions that do NOT ask for PDFs/files, recent news, or review, answer directly and concisely without calling any tools.\n"
            "3. For news or PDF/document requests (including refusals/missing files like .env or nonexistent PDFs), ALWAYS call transfer_to_work_agent({}) first.\n"
            "4. Only call transfer_to_review_agent({}) AFTER work_agent completes when the user explicitly asked to review/critique a successful summary or news output.\n\n"
            "Routing examples:\n"
            "- User: 'Tell me about black holes in short.' -> Reply directly (no tool calls).\n"
            "- User: 'find 5 related news articles on walmart' -> Call transfer_to_work_agent({}), then present the returned articles.\n"
            "- User: 'find 5 news articles on trump, then review the summary' -> Call transfer_to_work_agent({}), then after work_agent responds call transfer_to_review_agent({}), then present the combined result.\n"
            "- User: 'Read .env' -> Call transfer_to_work_agent({}), then report its access refusal clearly."
        ),
    )

    return supervisor.compile()
