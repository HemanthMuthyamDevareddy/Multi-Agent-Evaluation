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
    cache_dir = tmp_path / "cache"
    result = summarize_document(str(doc_file), prompt="Summarize", llm=echo, allowed_dir=allowed, cache_dir=cache_dir)
    assert len(echo.calls) >= 2
    assert result.startswith("SUMMARY_PART_")

    # Second question on the same document: section notes come from the cache, so only the final call runs.
    echo2 = EchoLLM()
    summarize_document(str(doc_file), prompt="List the risks", llm=echo2, allowed_dir=allowed, cache_dir=cache_dir)
    assert len(echo2.calls) == 1
    assert "List the risks" in echo2.calls[0]
    assert len(list(cache_dir.glob("*.json"))) == 1

    # use_cache=False rebuilds the notes.
    echo3 = EchoLLM()
    summarize_document(str(doc_file), prompt="Summarize", llm=echo3, allowed_dir=allowed, cache_dir=cache_dir, use_cache=False)
    assert len(echo3.calls) == len(echo.calls)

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
    assert nv_model.strip_message_names is True
    assert model.strip_message_names is False

    from essay_agent.llm.llm_proxy import is_local_chat_model

    # Hosted NVIDIA models use large document chunks; only the Ollama endpoint counts as local.
    assert is_local_chat_model(model) is True
    assert is_local_chat_model(nv_model) is False


def test_shared_throttle_spaces_requests_across_threads():
    import threading
    import time

    from essay_agent.llm.llm_proxy import _shared_throttle

    stamps: list[float] = []
    lock = threading.Lock()

    def hit():
        _shared_throttle("test-key", 0.05)
        with lock:
            stamps.append(time.monotonic())

    threads = [threading.Thread(target=hit) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stamps.sort()
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(stamps) == 6
    assert min(gaps) >= 0.04  # small tolerance for timer resolution


def test_tool_call_normalizer_waits_and_retries_on_429(monkeypatch):
    from langchain_core.messages import HumanMessage

    import essay_agent.llm.llm_proxy as proxy

    class RateLimited(Exception):
        status_code = 429

    class FlakyLLM(BaseChatModel):
        calls: list = []

        @property
        def _llm_type(self) -> str:
            return "flaky"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.calls.append(1)
            if len(self.calls) <= 2:
                raise RateLimited("Too Many Requests")
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    sleeps: list = []
    monkeypatch.setattr(proxy.time, "sleep", lambda s: sleeps.append(s))

    inner = FlakyLLM()
    out = proxy.ToolCallNormalizingChatModel(inner=inner, rate_limit_backoff_seconds=(1.0, 2.0)).invoke(
        [HumanMessage(content="hi")]
    )
    assert out.content == "ok" and len(inner.calls) == 3 and sleeps == [1.0, 2.0]

    from essay_agent.llm.usage import track_usage

    inner.calls.clear()
    with track_usage() as usage:
        proxy.ToolCallNormalizingChatModel(inner=inner, rate_limit_backoff_seconds=(1.0, 2.0)).invoke(
            [HumanMessage(content="hi")]
        )
    snap = usage.snapshot()
    assert snap["calls"] == 1 and snap["retries"] == 2

    class APIConnectionError(Exception):  # same name as openai's; matched by class name
        pass

    class Dropped(FlakyLLM):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.calls.append(1)
            if len(self.calls) == 1:
                raise APIConnectionError("Connection error.")
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    sleeps.clear()
    dropped = Dropped()
    dropped.calls = []
    out = proxy.ToolCallNormalizingChatModel(inner=dropped, rate_limit_backoff_seconds=(5.0,)).invoke(
        [HumanMessage(content="hi")]
    )
    assert out.content == "ok" and sleeps == [5.0]

    class BadRequest(Exception):
        status_code = 400

    class Rejects(FlakyLLM):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raise BadRequest("Invalid request")

    sleeps.clear()
    with pytest.raises(BadRequest):  # non-transient errors are never retried
        proxy.ToolCallNormalizingChatModel(inner=Rejects(), rate_limit_backoff_seconds=(5.0,)).invoke(
            [HumanMessage(content="hi")]
        )
    assert sleeps == []

    inner.calls.clear()
    with pytest.raises(RateLimited):  # waits exhausted, error surfaces
        proxy.ToolCallNormalizingChatModel(inner=inner, rate_limit_backoff_seconds=(1.0,)).invoke(
            [HumanMessage(content="hi")]
        )


def test_tool_call_normalizer_strips_message_names_only_when_enabled():
    from langchain_core.messages import HumanMessage, ToolMessage

    from essay_agent.llm.llm_proxy import ToolCallNormalizingChatModel

    class CapturingLLM(BaseChatModel):
        seen: list = []

        @property
        def _llm_type(self) -> str:
            return "capturing"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            self.seen.append(list(messages))
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    history = [
        HumanMessage(content="hi"),
        AIMessage(content="", name="supervisor", tool_calls=[{"name": "t", "args": {}, "id": "c1"}]),
        ToolMessage(content="done", tool_call_id="c1", name="t"),
    ]

    inner = CapturingLLM()
    ToolCallNormalizingChatModel(inner=inner, strip_message_names=True).invoke(history)
    assert all(getattr(m, "name", None) is None for m in inner.seen[-1])
    assert history[1].name == "supervisor"  # caller's messages are not mutated

    ToolCallNormalizingChatModel(inner=inner).invoke(history)
    assert inner.seen[-1][1].name == "supervisor"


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
