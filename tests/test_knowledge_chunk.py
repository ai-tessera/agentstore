"""knowledge chunking module unit tests (md heading-aware / txt paragraph / hard split with overlap / pdf extraction)"""

import pytest

from agentstore.knowledge import (
    chunk_document,
    chunk_hash,
    chunk_markdown,
    chunk_plain,
    extract_text,
)


class TestChunkMarkdown:
    def test_small_doc_single_chunk(self):
        text = "# 标题\n\n一些内容。\n\n## 小节\n\n更多内容。"
        chunks = chunk_markdown(text, target=800, overlap=100)
        assert len(chunks) == 1
        assert "标题" in chunks[0] and "更多内容" in chunks[0]

    def test_heading_aware_split(self):
        # each section ~60 chars, target=100 → at most one section per chunk, boundary aligned to heading
        sections = []
        for i in range(4):
            sections.append(f"## 第{i}节\n" + f"第{i}节内容。" * 8)
        text = "\n\n".join(sections)
        chunks = chunk_markdown(text, target=100, overlap=20)
        assert len(chunks) >= 3
        # heading should appear near the start of its chunk (heading-aware, don't push heading to chunk tail)
        for h in range(4):
            pos = min((c.find(f"## 第{h}节") for c in chunks if f"## 第{h}节" in c), default=-1)
            assert 0 <= pos < 30
        # all section content covered
        joined = "".join(chunks)
        for i in range(4):
            assert f"第{i}节内容" in joined

    def test_preamble_before_first_heading(self):
        text = "前言介绍。\n\n## 正文\n正文内容。"
        chunks = chunk_markdown(text, target=800, overlap=100)
        assert len(chunks) == 1
        assert "前言介绍" in chunks[0] and "正文内容" in chunks[0]


class TestChunkPlain:
    def test_paragraph_split(self):
        paras = [f"段落{i}。" + "内容。" * 20 for i in range(5)]  # ~50 chars each
        text = "\n\n".join(paras)
        chunks = chunk_plain(text, target=120, overlap=20)
        assert len(chunks) >= 2
        assert all("段落" in c for c in chunks)

    def test_overlap_between_packed_chunks(self):
        # each block 60 chars, target=100 → one per chunk, adjacent chunks retain 20-char overlap
        blocks = [f"{i:02d}" + "x" * 58 for i in range(4)]
        text = "\n\n".join(blocks)
        chunks = chunk_plain(text, target=100, overlap=20)
        assert len(chunks) == 4
        for prev, nxt in zip(chunks, chunks[1:]):
            assert nxt.startswith(prev[-20:])

    def test_oversized_block_hard_split_with_overlap(self):
        # contiguous locatable chars (no whitespace, avoid strip affecting boundaries)
        text = "".join(str(i % 10) for i in range(250))
        chunks = chunk_plain(text, target=100, overlap=20)
        assert [len(c) for c in chunks] == [100, 100, 90]
        # sliding window overlap: next chunk start == prev chunk end
        assert chunks[1][:20] == chunks[0][-20:]
        assert chunks[2][:20] == chunks[1][-20:]

    def test_empty_text(self):
        assert chunk_plain("", target=100, overlap=20) == []
        assert chunk_plain("   \n\n  ", target=100, overlap=20) == []


class TestChunkDocumentDispatch:
    def test_md_uses_heading_aware(self):
        text = "## A\n内容甲\n\n## B\n内容乙"
        chunks = chunk_document("doc.md", text, target=800, overlap=100)
        assert len(chunks) == 1

    def test_txt_uses_paragraph(self):
        text = "段一\n\n段二"
        chunks = chunk_document("doc.txt", text, target=800, overlap=100)
        assert chunks == ["段一\n\n段二"]


class TestExtractPdf:
    def test_extract_text_from_pdf(self):
        fpdf = pytest.importorskip("fpdf")
        pdf = fpdf.FPDF()
        pdf.add_page()
        pdf.set_font("helvetica", size=12)
        pdf.multi_cell(0, 10, "AgentStore knowledge import test.\nSecond line of pdf text.")
        data = bytes(pdf.output())
        text = extract_text("spec.pdf", data)
        assert "AgentStore knowledge import test" in text
        assert "Second line" in text

    def test_pdf_chunks_via_chunk_document(self):
        fpdf = pytest.importorskip("fpdf")
        pdf = fpdf.FPDF()
        pdf.add_page()
        pdf.set_font("helvetica", size=12)
        pdf.multi_cell(0, 10, "alpha beta gamma " * 30)
        text = extract_text("long.pdf", bytes(pdf.output()))
        chunks = chunk_document("long.pdf", text, target=100, overlap=20)
        assert len(chunks) >= 2


class TestChunkHash:
    def test_stable_and_distinct(self):
        assert chunk_hash("abc") == chunk_hash("abc")
        assert chunk_hash("abc") != chunk_hash("abd")
        assert len(chunk_hash("abc")) == 16
