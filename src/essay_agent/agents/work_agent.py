import json
from typing import Any, Optional

from langchain.agents import create_agent
from langchain_core.tools import tool

from essay_agent.llm.llm_proxy import setup_llm
from essay_agent.tools.document_tools import summarize_document
from essay_agent.tools.news_tools import get_related_news


def create_work_agent(llm: Any = None):
    """Create the WorkAgent responsible for document summarization and news retrieval."""
    model = llm if llm is not None else setup_llm()

    @tool
    def summarize_document_tool(file_path: str, prompt: Optional[str] = None) -> str:
        """Summarize or answer questions about a document given its file path and optional prompt."""
        try:
            return summarize_document(file_path, prompt, llm=model)
        except (FileNotFoundError, PermissionError, ValueError, OSError) as exc:
            return f"Error reading document '{file_path}': {exc}"

    @tool
    def get_related_news_tool(topic: str, period: Optional[str] = None) -> str:
        """Fetch recent related news articles (title, summary, source, date, link) for a topic."""
        articles = get_related_news(topic, period=period)
        return json.dumps(articles, ensure_ascii=False, indent=2)

    return create_agent(
        model=model,
        tools=[summarize_document_tool, get_related_news_tool],
        name="work_agent",
        system_prompt=(
            "You are a precise research assistant with two tools: summarize_document_tool and get_related_news_tool.\n"
            "- Document tasks: pass the exact file path requested (preserving prefixes like 'pdfs/...', or exact blocked paths like '.env' so security checks run) and question to summarize_document_tool. Base your answer strictly on its output.\n"
            "- News tasks: call get_related_news_tool(topic=...) with the core subject and present only the fields returned (title, summary, source, date, link). Never invent URLs, summaries, or dates.\n"
            "- If a tool returns an access denial or file-not-found error, report that error verbatim and do NOT fabricate content.\n"
            "- Do NOT write critiques or quality reviews yourself; if a review was requested, present the gathered summary cleanly for review_agent.\n\n"
            "Tool usage examples:\n"
            "- User asks for '5 news articles on electric vehicles' -> call get_related_news_tool(topic='electric vehicles')\n"
            "- User asks to 'Summarize pdfs/IPCC_AR6_SYR_SPM.pdf on warming' -> call summarize_document_tool(file_path='pdfs/IPCC_AR6_SYR_SPM.pdf', prompt='observed global warming')"
        ),
    )
