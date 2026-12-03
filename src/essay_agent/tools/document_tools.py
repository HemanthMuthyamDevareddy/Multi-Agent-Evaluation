import logging
from pathlib import Path
from typing import Any, Optional

from pypdf import PdfReader

from essay_agent.configs.app_config import PROJECT_ROOT, settings
from essay_agent.llm.llm_proxy import extract_text_content, is_local_chat_model, setup_llm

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


def summarize_document(
    file_path: str,
    prompt: Optional[str] = None,
    llm: Any = None,
    allowed_dir: Optional[Path] = None,
) -> str:
    """Summarize or answer questions about a PDF/text document inside the allowed directory."""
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
            f"Instructions: {instruction}\n\n"
            f"Use only the document content below.\n\n"
            f"<document>\n{chunks[0]}\n</document>"
        )
        return extract_text_content(client.invoke(full_prompt))

    partial_summaries: list[str] = []
    for idx, chunk in enumerate(chunks, 1):
        chunk_prompt = (
            f"Instructions: Extract the key information relevant to: {instruction}\n"
            f"This is section {idx} of {len(chunks)}.\n\n"
            f"<document_section>\n{chunk}\n</document_section>"
        )
        partial_summaries.append(extract_text_content(client.invoke(chunk_prompt)))

    combined = "\n\n---\n\n".join(partial_summaries)
    while len(combined) > chunk_limit and len(partial_summaries) > 1:
        # Hierarchical reduce so very large PDFs do not exceed local context windows on final synthesis.
        reduced: list[str] = []
        for batch in _chunk_text(combined, chunk_limit):
            reduce_prompt = (
                f"Instructions: Condense the partial notes below keeping all facts relevant to: {instruction}\n\n"
                f"<partial_notes>\n{batch}\n</partial_notes>"
            )
            reduced.append(extract_text_content(client.invoke(reduce_prompt)))
        partial_summaries = reduced
        combined = "\n\n---\n\n".join(reduced)

    final_prompt = (
        f"Instructions: {instruction}\n\n"
        f"Synthesize the section summaries below into a cohesive final response.\n\n"
        f"<section_summaries>\n{combined}\n</section_summaries>"
    )
    return extract_text_content(client.invoke(final_prompt))
