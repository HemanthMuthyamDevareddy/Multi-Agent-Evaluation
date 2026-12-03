from typing import Any

from langchain.agents import create_agent
from langchain_core.tools import tool

from essay_agent.llm.llm_proxy import setup_llm
from essay_agent.tools.critic_tools import critic_review


def create_review_agent(llm: Any = None):
    """Create the ReviewAgent responsible for critiquing generated content."""
    model = llm if llm is not None else setup_llm()

    @tool
    def review_tool(content: str) -> str:
        """Review generated content and provide detailed constructive feedback."""
        return critic_review(content, llm=model)

    return create_agent(
        model=model,
        tools=[review_tool],
        name="review_agent",
        system_prompt=(
            "You are a critical review agent. Your job is to critique generated content produced in the conversation above.\n"
            "1. Always call review_tool(content=<generated summary or article list from work_agent>) before responding.\n"
            "2. Present concise, concrete feedback covering relevance, completeness, factual coherence, clarity, and specific improvements.\n"
            "Example: if work_agent produced a 5-article news summary, pass that full summary text to review_tool(content=...) and return its structured critique."
        ),
    )
