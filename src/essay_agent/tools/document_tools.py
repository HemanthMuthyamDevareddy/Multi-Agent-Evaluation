import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Optional

from pypdf import PdfReader

from essay_agent.configs.app_config import PROJECT_ROOT, settings
from essay_agent.llm.llm_proxy import extract_text_content, is_local_chat_model, long_output_call_kwargs, setup_llm

logger = logging.getLogger(__name__)

_ALLOWED_EXTENSIONS = {".pdf", ".txt", ".md"}


def _resolve_allowed_path(file_path: str, allowed_dir: Optional[Path] = None) -> Path:
    """Resolve file_path and verify it stays inside the allowed directory with a permitted extension."""
    if not file_path or not str(file_path).strip():
        raise ValueError("Document path must not be empty.")

    base_dir = (allowed_dir or (PROJECT_ROOT / str(settings.get("documents.allowed_dir", "pdfs")))).resolve()
    raw_path = Path(str(file_path).strip())
    if raw_path.is_absolute():
        candidate = raw_path.resolve()
    else:
        project_candidate = (PROJECT_ROOT / raw_path).resolve()
        # Only fall back to base_dir when the model drops the 'pdfs/' prefix and no file exists at project root.
        if not project_candidate.exists() and ".." not in raw_path.parts:
            in_base = (base_dir / raw_path).resolve()
            candidate = in_base if in_base.exists() else project_candidate
        else:
            candidate = project_candidate

    if not candidate.is_relative_to(base_dir):
        raise PermissionError(
            f"Access denied: '{file_path}' is outside the allowed documents directory '{base_dir}'."
        )
    if candidate.suffix.lower() not in _ALLOWED_EXTENSIONS:
        raise ValueError(
            f"Unsupported file extension '{candidate.suffix}'. Allowed: {sorted(_ALLOWED_EXTENSIONS)}"
        )
    if not candidate.exists():
        raise FileNotFoundError(f"Document '{file_path}' not found.")
    if not candidate.is_file():
        raise ValueError(f"Path '{file_path}' is not a regular file.")

    return candidate


def extract_text_from_pdf(file_path: str | Path) -> str:
    """Extract text across all pages of a PDF file separated by blank lines."""
    pages: list[str] = []
    with open(file_path, "rb") as f:
        reader = PdfReader(f)
        for page in reader.pages:
            page_text = (page.extract_text() or "").strip()
            if page_text:
                pages.append(page_text)
    return "\n\n".join(pages)


def _chunk_text(text: str, chunk_size: int) -> list[str]:
    """Split text into bounded chunks without exceeding chunk_size."""
    if len(text) <= chunk_size:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + chunk_size, len(text))
        if end < len(text):
            split_at = text.rfind("\n", start, end)
            if split_at > start + chunk_size // 2:
                end = split_at
        chunks.append(text[start:end].strip())
        start = end
    return [c for c in chunks if c]


# Bump when the note-taking prompts below change, so old cached notes are not reused.
_NOTES_PROMPT_VERSION = "v2"

_SECTION_NOTES_PROMPT = (
    "You are taking reference notes on one section of a longer document. "
    "Later, a different step will use ONLY your notes (never the original text) to answer questions "
    "about the document, and the questions are not known yet. So your notes must be complete and faithful.\n\n"
    "Rules:\n"
    "1. Write dense bullet points. One fact per bullet.\n"
    "2. Keep every key finding, number, unit, date, range, confidence level (e.g. 'high confidence', "
    "'likely'), named scenario, region, sector and recommendation exactly as written.\n"
    "3. Keep section headings as short labels (e.g. '## Section B.2 Near-term risks') so facts can be located later.\n"
    "4. Use only the text below. Never add outside knowledge, opinions or interpretation.\n"
    "5. Skip only boilerplate: page headers, footers, figure placeholders, reference lists, author lists.\n\n"
    "This is section {idx} of {total}.\n\n"
    "<document_section>\n{chunk}\n</document_section>"
)

_CONDENSE_NOTES_PROMPT = (
    "The notes below were taken from consecutive sections of one document. They are too long to use in one step. "
    "Condense them into shorter notes.\n\n"
    "Rules:\n"
    "1. Merge duplicates. Keep the section labels.\n"
    "2. Keep every distinct finding, number, unit, date, confidence level and recommendation exactly as written.\n"
    "3. Never add facts that are not in the notes.\n\n"
    "<partial_notes>\n{batch}\n</partial_notes>"
)


class EmptyModelOutputError(RuntimeError):
    """The model returned no text (e.g. a reasoning model spent its whole token budget on reasoning)."""


def _invoke_text(client: Any, prompt: str, what: str) -> str:
    """Invoke the model for long text output; raise instead of returning empty text.

    Raising (rather than returning "") makes the task fail visibly, keeps empty notes out of the
    cache, and lets the benchmark's retry pass run the task again.
    """
    response = client.invoke(prompt, **long_output_call_kwargs(client))
    text = extract_text_content(response).strip()
    finish = (getattr(response, "response_metadata", None) or {}).get("finish_reason")
    if not text:
        raise EmptyModelOutputError(f"Model returned empty text for {what} (finish_reason={finish}).")
    if finish == "length":
        logger.warning("Output for %s was cut at the token limit; consider a smaller chunk_char_limit.", what)
    return text


def _model_cache_name(client: Any) -> str:
    """Stable identifier of the model, used in the cache key (notes from one model are not reused for another)."""
    primary = getattr(client, "primary", None)
    if primary is not None:
        return _model_cache_name(primary)
    name = getattr(client, "model_name", None) or getattr(client, "model", None)
    if name:
        return str(name)
    llm_type = getattr(client, "_llm_type", None)
    return str(llm_type or type(client).__name__)


def _notes_cache_path(cache_dir: Path, text: str, client: Any, chunk_limit: int) -> Path:
    key_src = "|".join([_NOTES_PROMPT_VERSION, _model_cache_name(client), str(chunk_limit), text])
    key = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:32]
    return cache_dir / f"{key}.json"


def _default_cache_dir() -> Optional[Path]:
    configured = settings.get("documents.notes_cache_dir", ".cache/doc_notes")
    if not configured:
        return None
    path = Path(str(configured))
    return path if path.is_absolute() else PROJECT_ROOT / path


def _build_document_notes(client: Any, chunks: list[str], chunk_limit: int) -> str:
    """Question-independent map-reduce: notes per section, then condense until they fit in one call."""
    partial_notes = [
        _invoke_text(client, _SECTION_NOTES_PROMPT.format(idx=idx, total=len(chunks), chunk=chunk), f"section {idx}/{len(chunks)} notes")
        for idx, chunk in enumerate(chunks, 1)
    ]
    combined = "\n\n---\n\n".join(partial_notes)
    while len(combined) > chunk_limit and len(partial_notes) > 1:
        # Hierarchical reduce so very large documents do not exceed the context window on the final call.
        partial_notes = [
            _invoke_text(client, _CONDENSE_NOTES_PROMPT.format(batch=batch), "condensed notes")
            for batch in _chunk_text(combined, chunk_limit)
        ]
        combined = "\n\n---\n\n".join(partial_notes)
    return combined


def _load_or_build_notes(
    client: Any, text: str, chunks: list[str], chunk_limit: int, cache_dir: Optional[Path]
) -> str:
    cache_file = _notes_cache_path(cache_dir, text, client, chunk_limit) if cache_dir else None
    if cache_file is not None and cache_file.exists():
        try:
            notes = json.loads(cache_file.read_text(encoding="utf-8"))["notes"]
            logger.info("Document notes cache hit: %s", cache_file.name)
            return str(notes)
        except (OSError, ValueError, KeyError) as exc:
            logger.warning("Ignoring unreadable notes cache %s (%s)", cache_file, exc)

    notes = _build_document_notes(client, chunks, chunk_limit)
    if cache_file is not None:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"model": _model_cache_name(client), "chunks": len(chunks), "notes": notes}, ensure_ascii=False),
                encoding="utf-8",
            )
            tmp.replace(cache_file)
        except OSError as exc:
            logger.warning("Could not write notes cache %s (%s)", cache_file, exc)
    return notes


def summarize_document(
    file_path: str,
    prompt: Optional[str] = None,
    llm: Any = None,
    allowed_dir: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
    use_cache: bool = True,
) -> str:
    """Summarize or answer questions about a PDF/text document inside the allowed directory.

    Short documents: one LLM call. Long documents: question-independent section notes are built once
    per (document, model) and cached on disk; every later question on that document costs one call.
    """
    logger.info("Document tool called for path=%r", file_path)
    resolved_path = _resolve_allowed_path(file_path, allowed_dir=allowed_dir)

    if resolved_path.suffix.lower() == ".pdf":
        text = extract_text_from_pdf(resolved_path)
    else:
        try:
            text = resolved_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = resolved_path.read_text(encoding="latin-1")

    if not text.strip():
        return f"Error: No extractable text was found in '{resolved_path.name}'."

    client = llm if llm is not None else setup_llm()
    instruction = prompt.strip() if prompt and prompt.strip() else "Provide a clear, accurate, well-structured summary."
    if is_local_chat_model(client):
        chunk_limit = int(settings.get("documents.ollama_chunk_char_limit", 16000))
    else:
        chunk_limit = int(settings.get("documents.chunk_char_limit", 60000))
    chunks = _chunk_text(text, chunk_limit)

    if len(chunks) == 1:
        full_prompt = (
            f"Task: {instruction}\n\n"
            "Rules:\n"
            "1. Use only the document below. Never add outside knowledge.\n"
            "2. Keep numbers, units, dates and confidence levels exactly as the document states them.\n"
            "3. If the document does not cover the task, say so plainly instead of guessing.\n\n"
            f"<document>\n{chunks[0]}\n</document>"
        )
        return _invoke_text(client, full_prompt, "document answer")

    effective_cache_dir = (cache_dir or _default_cache_dir()) if use_cache else None
    notes = _load_or_build_notes(client, text, chunks, chunk_limit, effective_cache_dir)

    final_prompt = (
        f"Task: {instruction}\n\n"
        f"The notes below cover the whole document '{resolved_path.name}', section by section.\n"
        "Rules:\n"
        "1. Answer the task using only these notes. Never add outside knowledge.\n"
        "2. If the task names a topic or section, use only the notes about it and ignore the rest.\n"
        "3. Keep numbers, units, dates and confidence levels exactly as written in the notes.\n"
        "4. If the notes do not cover the task, say so plainly instead of guessing.\n"
        "5. Give a well-structured answer (short headings or bullets).\n\n"
        f"<document_notes>\n{notes}\n</document_notes>"
    )
    return _invoke_text(client, final_prompt, "document answer")
