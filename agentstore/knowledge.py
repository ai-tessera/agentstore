"""AgentStore knowledge document processing: text extraction + chunking (base component for RAG memory import)

Supported formats: md / txt / pdf (pdf text extracted via pypdf then chunked as plain text).
Chunking strategy:
  - md: heading-aware (new chunk on each heading), then greedy packing by target length
  - txt/pdf: blank-line paragraph splitting, then greedy packing by target length
  - Single block exceeding target length: hard split (sliding window + overlap)
  - Adjacent chunks retain overlap to mitigate boundary semantic breaks
"""

import hashlib
import io
import re

# Default chunking parameters (consistent with p5 design)
DEFAULT_TARGET = 800  # target chunk length (chars)
DEFAULT_OVERLAP = 100  # overlap between adjacent chunks (chars)

TEXT_EXTS = {".md", ".markdown", ".txt", ".text"}
PDF_EXTS = {".pdf"}
SUPPORTED_EXTS = TEXT_EXTS | PDF_EXTS

_MD_HEADING = re.compile(r"(?m)(?=^#{1,6}\s)")  # split before headings (keep heading at chunk start)
_BLANK_PARA = re.compile(r"\n\s*\n")  # split by blank lines


def extract_text(filename: str, data: bytes) -> str:
    """Extract plain text from file bytes

    md/txt decoded as utf-8; pdf extracted page by page via pypdf (scanned docs
    without text layer yield empty string, caller decides whether to error).
    """
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in PDF_EXTS:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages = [(page.extract_text() or "") for page in reader.pages]
        return "\n\n".join(p for p in pages if p.strip())
    return data.decode("utf-8")


def chunk_hash(text: str) -> str:
    """Chunk content fingerprint (for idempotent dedup)"""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _hard_split(text: str, target: int, overlap: int) -> list[str]:
    """Hard split for oversized single block: sliding window of target length with overlap"""
    chunks = []
    start = 0
    while start < len(text):
        end = start + target
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(text):
            break
        start = end - overlap
    return chunks


def _pack_blocks(blocks: list[str], target: int, overlap: int) -> list[str]:
    """Greedily pack semantic blocks into chunks not exceeding target, with overlap between chunks"""
    chunks: list[str] = []
    current = ""
    for block in blocks:
        if len(block) > target:
            # Single block too large: flush current chunk, then hard-split this block
            if current.strip():
                chunks.append(current.strip())
                current = ""
            chunks.extend(_hard_split(block, target, overlap))
            continue
        if current and len(current) + len(block) + 2 > target:
            chunks.append(current.strip())
            # Overlap: new chunk starts with tail of previous chunk
            tail = current[-overlap:] if overlap > 0 else ""
            current = (tail + "\n\n" + block) if tail else block
        else:
            current = (current + "\n\n" + block) if current else block
    if current.strip():
        chunks.append(current.strip())
    return chunks


def chunk_markdown(text: str, target: int = DEFAULT_TARGET, overlap: int = DEFAULT_OVERLAP) -> list[str]:
    """Heading-aware markdown chunking: split by headings first, then pack"""
    sections = [s for s in _MD_HEADING.split(text) if s.strip()]
    return _pack_blocks(sections, target, overlap)


def chunk_plain(text: str, target: int = DEFAULT_TARGET, overlap: int = DEFAULT_OVERLAP) -> list[str]:
    """Plain text chunking: split by blank-line paragraphs, then pack (suitable for txt & pdf extracted text)"""
    paras = [p for p in _BLANK_PARA.split(text) if p.strip()]
    return _pack_blocks(paras, target, overlap)


def chunk_document(filename: str, text: str, target: int = DEFAULT_TARGET, overlap: int = DEFAULT_OVERLAP) -> list[str]:
    """Select chunking strategy by file type"""
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in {".md", ".markdown"}:
        return chunk_markdown(text, target, overlap)
    return chunk_plain(text, target, overlap)
