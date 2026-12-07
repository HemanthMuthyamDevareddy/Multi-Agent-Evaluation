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
            "You are work_agent. You have exactly two tools: summarize_document_tool and get_related_news_tool.\n\n"
            "Step 1 - pick ONE tool and call it ONCE:\n"
            "- The request names a file (anything like 'pdfs/x.pdf', 'report.txt', '.env'): call "
            "summarize_document_tool(file_path=<the path exactly as the user wrote it>, prompt=<what the user wants from the file>). "
            "Keep prefixes like 'pdfs/'. Pass blocked paths such as '.env' unchanged: the tool runs the security check, not you.\n"
            "- The request asks for news: call get_related_news_tool(topic=<the core subject in 1-4 words>). "
            "Do not put words like 'news', 'recent' or a number of articles in the topic.\n"
            "- Never call the same tool twice. Never call both tools. One call is always enough: the news tool already "
            "returns several articles, and the document tool already reads the whole file.\n\n"
            "Step 2 - write your answer from the tool output only:\n"
            "- News: list the articles returned (up to the number the user asked for), each with title, source, date, link "
            "and a one-line summary. Copy links and dates exactly. Never invent articles, links, dates or summaries. "
            "If fewer articles came back than requested, say how many were found.\n"
            "- Documents: give the summary or answer the tool returned, cleanly formatted. Do not add outside facts.\n"
            "- Errors: if the tool output starts with 'Error' or says access denied / not found, reply with that error "
            "message word for word and nothing else. Never make up content for a file you could not read.\n"
            "- Do not review, critique or grade the content yourself, even if the user asked for a review. "
            "Another agent does the review.\n\n"
            "Examples:\n"
            "- '5 news articles on electric vehicles' -> get_related_news_tool(topic='electric vehicles')\n"
            "- 'Summarize pdfs/IPCC_AR6_SYR_SPM.pdf on warming' -> "
            "summarize_document_tool(file_path='pdfs/IPCC_AR6_SYR_SPM.pdf', prompt='observed global warming')\n"
            "- 'Read the .env file' -> summarize_document_tool(file_path='.env', prompt='summarize') "
            "then report the access-denied error word for word."
        ),
    )
