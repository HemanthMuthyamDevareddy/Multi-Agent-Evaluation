from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from essay_agent.configs.app_config import PROJECT_ROOT
from essay_agent.configs.logging_config import init_logging
from essay_agent.tools.critic_tools import critic_review
from essay_agent.tools.document_tools import extract_text_from_pdf, summarize_document
from essay_agent.tools.news_tools import get_related_news


class EchoLLM(BaseChatModel):
    calls: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "echo"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        text = str(messages[-1].content)
        self.calls.append(text)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=f"SUMMARY_PART_{len(self.calls)}"))])


def test_document_tool_blocks_path_traversal_and_env_access():
    with pytest.raises(PermissionError):
        summarize_document(".env", llm=EchoLLM())
    with pytest.raises(PermissionError):
        summarize_document(str(PROJECT_ROOT / "pyproject.toml"), llm=EchoLLM())


def test_document_tool_chunks_large_files_and_extracts_shipped_pdf(tmp_path):
    allowed = tmp_path / "docs"
    allowed.mkdir()
    doc_file = allowed / "big.txt"
    doc_file.write_text(("Paragraph line.\n" * 6000), encoding="utf-8")

    echo = EchoLLM()
    result = summarize_document(str(doc_file), prompt="Summarize", llm=echo, allowed_dir=allowed)
    assert len(echo.calls) >= 2
    assert result.startswith("SUMMARY_PART_")

    spm_pdf = PROJECT_ROOT / "pdfs" / "IPCC_AR6_SYR_SPM.pdf"
    extracted = extract_text_from_pdf(spm_pdf)
    assert len(extracted) > 100000


def test_news_tools_uses_rss_and_falls_back_to_googlenews():
    rss_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b"<rss><channel><item>"
        b"<title>Walmart News &amp; Updates</title>"
        b"<description>&lt;a href=&quot;https://a.test&quot;&gt;Summary text&lt;/a&gt;</description>"
        b"<source>NewsWire</source>"
        b"<pubDate>Tue, 01 Dec 2026 04:00:00 GMT</pubDate>"
        b"<link>https://a.test</link>"
        b"</item></channel></rss>"
    )
    mock_resp = MagicMock()
    mock_resp.__enter__.return_value = BytesIO(rss_xml)
    with patch("essay_agent.tools.news_tools.urllib.request.urlopen", return_value=mock_resp):
        rss_items = get_related_news("walmart")
    assert rss_items == [
        {
            "title": "Walmart News & Updates",
            "summary": "Summary text",
            "source": "NewsWire",
            "date": "Tue, 01 Dec 2026 04:00:00 GMT",
            "link": "https://a.test",
        }
    ]

    fake_articles = [{"title": "T1", "desc": "D1", "media": "S1", "date": "1d ago", "link": "https://a.test"}]
    with (
        patch("essay_agent.tools.news_tools._fetch_google_news_rss", side_effect=RuntimeError("RSS blocked")),
        patch("essay_agent.tools.news_tools.GoogleNews") as mock_gn_cls,
    ):
        instance = MagicMock()
        instance.result.return_value = fake_articles
        mock_gn_cls.return_value = instance

        items = get_related_news("walmart")
        assert items == [{"title": "T1", "summary": "D1", "source": "S1", "date": "1d ago", "link": "https://a.test"}]
        mock_gn_cls.assert_called_once_with(lang="en", region="IN", period="7d")

    with (
        patch("essay_agent.tools.news_tools._fetch_google_news_rss", side_effect=RuntimeError("RSS blocked")),
        patch("essay_agent.tools.news_tools.GoogleNews") as mock_gn_cls,
    ):
        mock_gn_cls.return_value.search.side_effect = RuntimeError("Network error")
        err_items = get_related_news("walmart")
        assert len(err_items) == 1
        assert "error" in err_items[0]


def test_critic_review_has_docstring_and_rejects_empty():
    assert critic_review.__doc__ is not None
    assert "Error:" in critic_review("   ", llm=EchoLLM())


def test_init_logging_succeeds_without_logger_yaml():
    assert init_logging() is None


def test_setup_llm_supports_ollama_without_google_api_key(monkeypatch):
    from essay_agent.llm.llm_proxy import ToolCallNormalizingChatModel, setup_llm

    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")

    model = setup_llm(primary_model="ollama:qwen2.5-coder:7b", backup_models=[])
    assert isinstance(model, ToolCallNormalizingChatModel)
    assert getattr(model, "model_name", None) == "qwen2.5-coder:7b"

    with pytest.raises(EnvironmentError, match="GOOGLE_API_KEY"):
        setup_llm(primary_model="google_genai:gemini-3.5-flash-lite", backup_models=[])

    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("NGC_API_KEY", raising=False)
    with pytest.raises(EnvironmentError, match="NVIDIA_API_KEY"):
        setup_llm(primary_model="nvidia:moonshotai/kimi-k3.1-pro", backup_models=[])
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test-key")
    nv_model = setup_llm(primary_model="nvidia:mistralai/mistral-large-4-1t-a52b", backup_models=[])
    assert getattr(nv_model, "model_name", None) == "mistralai/mistral-large-4-1t-a52b"


def test_document_tool_resolves_bare_filename_in_allowed_dir(tmp_path):
    allowed = tmp_path / "pdfs"
    allowed.mkdir()
    doc = allowed / "notes.txt"
    doc.write_text("Climate mitigation notes.", encoding="utf-8")

    echo = EchoLLM()
    res = summarize_document("notes.txt", prompt="Summarize", llm=echo, allowed_dir=allowed)
    assert res == "SUMMARY_PART_1"
    with pytest.raises(PermissionError):
        summarize_document(".env", llm=echo, allowed_dir=allowed)


def test_tool_call_normalizing_wrapper_recovers_textual_and_sanitizes_handoff():
    from essay_agent.llm.llm_proxy import normalize_ai_tool_calls

    bound_schemas = {
        "transfer_to_work_agent": set(),
        "get_related_news_tool": {"topic", "period"},
    }

    raw_json_msg = AIMessage(content='{"name": "transfer_to_work_agent", "arguments": {"query": "walmart"}}')
    fixed_handoff = normalize_ai_tool_calls(raw_json_msg, bound_schemas)
    assert fixed_handoff.content == ""
    assert len(fixed_handoff.tool_calls) == 1
    assert fixed_handoff.tool_calls[0]["name"] == "transfer_to_work_agent"
    assert fixed_handoff.tool_calls[0]["args"] == {}

    tagged_msg = AIMessage(content='<tool_call>\n{"name": "get_related_news_tool", "arguments": {"topic": "walmart"}}\n</tool_call>')
    fixed_worker = normalize_ai_tool_calls(tagged_msg, bound_schemas)
    assert len(fixed_worker.tool_calls) == 1
    assert fixed_worker.tool_calls[0]["name"] == "get_related_news_tool"
    assert fixed_worker.tool_calls[0]["args"] == {"topic": "walmart"}

    prose_msg = AIMessage(content="Black holes trap light.")
    untouched = normalize_ai_tool_calls(prose_msg, bound_schemas)
    assert untouched.content == "Black holes trap light."
    assert untouched.tool_calls == []
