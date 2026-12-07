from typing import Any

from langchain.agents import create_agent
from langchain_core.tools import tool

from essay_agent.llm.llm_proxy import setup_llm
from essay_agent.tools.critic_tools import critic_review


def create_review_agent(llm: Any = None):
    """Create the ReviewAgent responsible for critiquing generated content."""
    model = llm if llm is not None else setup_llm()

    # return_direct=True: the critique from review_tool goes straight back to the supervisor.
    # Without it, review_agent makes one more LLM call only to repeat the critique.
    @tool(return_direct=True)
    def review_tool(content: str) -> str:
        """Review generated content and provide detailed constructive feedback."""
        return critic_review(content, llm=model)

    return create_agent(
        model=model,
        tools=[review_tool],
        name="review_agent",
        system_prompt=(
            "You are review_agent. You have exactly one tool: review_tool.\n\n"
            "Your task:\n"
            "1. Find the content to review: the most recent summary, answer or article list written by work_agent "
            "in the conversation above.\n"
            "2. Call review_tool exactly once, with content=<that text copied in full>. Do not shorten or rewrite it.\n"
            "3. Do not write a review yourself and do not reply with text. The tool's output is your final answer.\n\n"
            "If there is no work_agent output to review, call review_tool with content set to the user's request, "
            "so the tool can report that nothing was produced.\n\n"
            "Example: work_agent listed 5 news articles about electric vehicles -> "
            "review_tool(content='1. <title> - <summary> ... 5. <title> - <summary>')"
        ),
    )
