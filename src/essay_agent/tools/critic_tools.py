import logging
from typing import Any

from essay_agent.llm.llm_proxy import extract_text_content, long_output_call_kwargs, setup_llm

logger = logging.getLogger(__name__)

_REVIEW_PROMPT = """You are a strict, constructive reviewer. Review the content below.

Check each criterion and give a verdict (Good / Needs work) with one or two concrete reasons:
1. Relevance: does the content answer what was asked?
2. Completeness: are requested items all present (e.g. the requested number of articles, the requested focus)?
3. Factual coherence: are there contradictions, unsupported claims, or details that look invented (URLs, dates, numbers)?
4. Clarity and organization: is it easy to read and well structured?

Then list up to 3 specific improvements, most important first.

Rules:
- Judge only the content below. Do not add new facts about the topic.
- If the content is an error message or is empty, say so and do not invent a review of missing content.
- Keep the whole review under 250 words.

Output format:
VERDICTS:
- Relevance: <Good/Needs work> - <reason>
- Completeness: <Good/Needs work> - <reason>
- Factual coherence: <Good/Needs work> - <reason>
- Clarity: <Good/Needs work> - <reason>
IMPROVEMENTS:
1. <improvement>

<content>
{content}
</content>"""


def critic_review(content: str, llm: Any = None) -> str:
    """Review content and provide specific, constructive feedback on accuracy, completeness, and clarity."""
    if not content or not content.strip():
        return "Error: No content provided for review."

    logger.info("Review tool called")
    client = llm if llm is not None else setup_llm()
    response = client.invoke(
        [{"role": "user", "content": _REVIEW_PROMPT.format(content=content)}], **long_output_call_kwargs(client)
    )
    return extract_text_content(response)
