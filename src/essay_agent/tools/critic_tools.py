import logging
from typing import Any

from essay_agent.llm.llm_proxy import extract_text_content, setup_llm

logger = logging.getLogger(__name__)


def critic_review(content: str, llm: Any = None) -> str:
    """Review content and provide specific, constructive feedback on accuracy, completeness, and clarity."""
    if not content or not content.strip():
        return "Error: No content provided for review."

    logger.info("Review tool called")
    client = llm if llm is not None else setup_llm()
    prompt = (
        "You are a thorough, constructive critic. Review the content below for relevance, "
        "completeness, factual coherence, clarity, and organization. "
        "Highlight both strengths and concrete, specific improvements.\n\n"
        f"Content:\n{content}"
    )
    response = client.invoke([{"role": "user", "content": prompt}])
    return extract_text_content(response)
