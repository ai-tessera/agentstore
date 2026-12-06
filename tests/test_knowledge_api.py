"""Knowledge document import API integration tests (/knowledge/docs)

Test stack consistent with test_api.py: local storage + qdrant local + fastembed offline.
verbatim mode no LLM needed, fully verifiable offline; infer mode only verifies endpoint tolerance.
Isolate shared /tmp test data with unique source names.
"""

import base64
import os
import uuid

import pytest

pytestmark = pytest.mark.integration
from fastapi.testclient import TestClient

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from api_server import app


@pytest.fixture
def client():
    return TestClient(app)


def _uid() -> str:
    return uuid.uuid4().hex[:8]


def _md_doc(marker: str, tail: str = "五分钟内完成") -> str:
    """Three-section md: each section >400 chars, target=800 header-aware packaging → 3 chunks (section/chunk alignment)

    tail param equi-length substitution ("五分钟"→"十分钟") only affects last section, used for
    "updated doc only adds changed chunks" idempotency test.
    """
    s1 = f"{marker} 网关巡检：检查连接池、证书有效期、限流阈值。" * 13
    s2 = f"{marker} 蓝绿部署：先切 10% 流量，观察错误率与延迟。" * 13
    s3 = f"{marker} 回滚操作：rollback --to-stable，验证核心接口，{tail}。" * 13
    return (
        f"# {marker} 网关运维手册\n\n"
        f"网关 {marker} 的超时参数是 47 秒，重试 3 次。\n\n{s1}\n\n"
        f"## 部署\n\n{s2}\n\n"
        f"## 回滚\n\n{s3}"
    )


class TestImportVerbatim:
    def test_import_md_creates_chunk_memories(self, client):
        marker = _uid()
        resp = client.post(
            "/knowledge/docs",
            json={
                "source": f"manual-{marker}.md",
                "user_id": "default",
                "content": _md_doc(marker),
                "infer": False,
                "tags": ["运维", marker],
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["chunks_total"] >= 2
        assert data["chunks_new"] == data["chunks_total"]
        assert data["chunks_skipped"] == 0
        # verbatim: one chunk one memory
        assert data["memories_created"] == data["chunks_new"]
        assert f"manual-{marker}.md" in data["s3_path"]
        assert "knowledge/" in data["s3_path"]

        # Unified recall: single collection semantic search hits chunks, metadata includes knowledge tags
        resp = client.post(
            "/v3/memories/search/",
            json={
                "query": f"{marker} 网关超时参数",
                "user_id": "default",
                "top_k": 5,
            },
        )
        hits = [r for r in resp.json()["results"] if r.get("metadata", {}).get("source") == f"manual-{marker}.md"]
        assert hits, "Search should hit imported knowledge chunks"
        meta = hits[0]["metadata"]
        assert meta["type"] == "knowledge"
        assert isinstance(meta["chunk_index"], int)
        assert sorted(meta["tags"]) == sorted(["运维", marker])
        assert any("knowledge/" in ref for ref in meta["refs"])
        # verbatim: memory content is the original text chunk (contains "47 秒" detail, zero extraction loss)
        assert any("47 秒" in h["memory"] for h in hits)

    def test_import_idempotent_rerun(self, client):
        marker = _uid()
        body = {"source": f"idem-{marker}.md", "user_id": "default", "content": _md_doc(marker), "infer": False}
        first = client.post("/knowledge/docs", json=body).json()
        assert first["chunks_new"] == first["chunks_total"]
        # Re-run: all skipped by chunk hash, zero new additions
        second = client.post("/knowledge/docs", json=body).json()
        assert second["chunks_new"] == 0
        assert second["chunks_skipped"] == second["chunks_total"]
        assert second["memories_created"] == 0

    def test_import_updated_doc_is_new_doc(self, client):
        """Content-addressed (T7): any content change = new doc_id = full new document import

        Unlike the old "same-name overwrite + incremental chunks" semantics: v1 objects/vectors left as orphans,
        knowledge get queries by source return the latest version.
        """
        marker = _uid()
        source = f"upd-{marker}.md"
        v1 = _md_doc(marker)
        r1 = client.post(
            "/knowledge/docs",
            json={
                "source": source,
                "user_id": "default",
                "content": v1,
                "infer": False,
            },
        ).json()
        # Equi-length change to "rollback" section: content change → doc_id change → all chunks imported as new doc
        v2 = _md_doc(marker, tail="十分钟内完成")
        r2 = client.post(
            "/knowledge/docs",
            json={
                "source": source,
                "user_id": "default",
                "content": v2,
                "infer": False,
            },
        ).json()
        assert r2["doc_id"] != r1["doc_id"]
        assert r2["chunks_new"] == r2["chunks_total"]
        assert r2["chunks_skipped"] == 0
        # Same-name query returns latest version (v2)
        got = client.get("/knowledge/docs/content", params={"source": source, "user_id": "default"}).json()
        assert got["content"] == v2
        assert got["doc_id"] == r2["doc_id"]

    def test_import_same_name_different_dirs_no_clobber(self, client):
        """Content-addressed (T7): cross-directory same-name files don't clobber each other (regression fix for basename overwrite)"""
        marker = _uid()
        body_a = {"source": f"a/notes-{marker}.md", "user_id": "default", "content": f"甲目录 {marker}", "infer": False}
        body_b = {"source": f"b/notes-{marker}.md", "user_id": "default", "content": f"乙目录 {marker}", "infer": False}
        ra = client.post("/knowledge/docs", json=body_a).json()
        rb = client.post("/knowledge/docs", json=body_b).json()
        assert ra["doc_id"] != rb["doc_id"]
        got_a = client.get("/knowledge/docs/content", params={"source": body_a["source"], "user_id": "default"}).json()
        got_b = client.get("/knowledge/docs/content", params={"source": body_b["source"], "user_id": "default"}).json()
        assert got_a["content"] == body_a["content"]
        assert got_b["content"] == body_b["content"]

    def test_dry_run_writes_nothing(self, client):
        marker = _uid()
        resp = client.post(
            "/knowledge/docs",
            json={
                "source": f"dry-{marker}.md",
                "user_id": "default",
                "content": _md_doc(marker),
                "infer": False,
                "dry_run": True,
            },
        )
        assert resp.status_code == 200
        plan = resp.json()
        assert plan["dry_run"] is True
        assert plan["chunks_new"] == plan["chunks_total"]
        # Preview doesn't persist data: not searchable, not in listing
        hits = client.post(
            "/v3/memories/search/",
            json={
                "query": marker,
                "user_id": "default",
                "top_k": 10,
            },
        ).json()["results"]
        assert not any(r.get("metadata", {}).get("source") == f"dry-{marker}.md" for r in hits)
        docs = client.get("/knowledge/docs", params={"user_id": "default"}).json()["docs"]
        assert not any(d["source"] == f"dry-{marker}.md" for d in docs)


class TestImportPdf:
    def _make_pdf(self, text: str) -> str:
        fpdf = pytest.importorskip("fpdf")
        pdf = fpdf.FPDF()
        pdf.add_page()
        pdf.set_font("helvetica", size=12)
        pdf.multi_cell(0, 10, text)
        return base64.b64encode(bytes(pdf.output())).decode("ascii")

    def test_import_pdf_binary(self, client):
        marker = _uid()
        resp = client.post(
            "/knowledge/docs",
            json={
                "source": f"spec-{marker}.pdf",
                "user_id": "default",
                "content_base64": self._make_pdf(f"timeout value is {marker} seconds."),
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["chunks_total"] >= 1
        assert data["memories_created"] >= 1
        assert data["s3_path"].endswith(f"spec-{marker}.pdf")

        # pdf extracted text in vector store, searchable
        hits = client.post(
            "/v3/memories/search/",
            json={
                "query": f"timeout {marker}",
                "user_id": "default",
                "top_k": 5,
            },
        ).json()["results"]
        assert any(r.get("metadata", {}).get("source") == f"spec-{marker}.pdf" for r in hits)

    def test_scanned_pdf_rejected(self, client):
        fpdf = pytest.importorskip("fpdf")
        pdf = fpdf.FPDF()
        pdf.add_page()  # Empty page: no text layer, simulates scanned document
        resp = client.post(
            "/knowledge/docs",
            json={
                "source": f"scan-{uuid.uuid4().hex[:8]}.pdf",
                "user_id": "default",
                "content_base64": base64.b64encode(bytes(pdf.output())).decode("ascii"),
            },
        )
        assert resp.status_code == 400
        assert "no usable text" in resp.json()["detail"]


class TestWildcardFilterNormalization:
    def test_or_star_user_id_filter_normalized(self, client):
        """Plugin global recall form {OR:[{user_id:"*"}]} must match hits (nested user_id sub-filter stripping regression)

        OSS mem0 + lancedb client filtering matches "*" literally → global search once returned 0 (p6 observed).
        """
        marker = _uid()
        client.post(
            "/knowledge/docs",
            json={
                "source": f"wild-{marker}.md",
                "user_id": "default",
                "content": f"{marker} 通配过滤验证：备用通道切换阈值是连续 3 次失败。",
                "infer": False,
            },
        )
        resp = client.post(
            "/v3/memories/search/",
            json={
                "query": f"{marker} 备用通道切换阈值",
                "top_k": 5,
                "filters": {"OR": [{"user_id": "*"}]},
            },
        )
        assert resp.status_code == 200
        hits = [r for r in resp.json()["results"] if (r.get("metadata") or {}).get("source") == f"wild-{marker}.md"]
        assert hits, "OR user_id=* global search form should hit (nested user_id stripped then flat normalize fallback)"


class TestListKnowledgeDocs:
    def test_list_shows_imported_doc(self, client):
        marker = _uid()
        client.post(
            "/knowledge/docs",
            json={
                "source": f"list-{marker}.md",
                "user_id": "default",
                "content": _md_doc(marker),
                "infer": False,
                "tags": [marker],
            },
        )
        resp = client.get("/knowledge/docs", params={"user_id": "default"})
        assert resp.status_code == 200
        docs = {d["source"]: d for d in resp.json()["docs"]}
        assert f"list-{marker}.md" in docs
        entry = docs[f"list-{marker}.md"]
        assert entry["chunks"] >= 2
        assert marker in entry["tags"]
        assert "knowledge/" in entry["s3_path"]


class TestGetKnowledgeContent:
    def test_content_fetch_roundtrip_and_404(self, client):
        """refs traceability loop: import → fetch original by source; pdf returns extracted text; unknown source → 404"""
        marker = _uid()
        source = f"fetch-{marker}.md"
        content = _md_doc(marker)
        client.post(
            "/knowledge/docs",
            json={
                "source": source,
                "user_id": "default",
                "content": content,
                "infer": False,
                "tags": [marker],
            },
        )

        # Text content fetch (byte-level identical)
        resp = client.get("/knowledge/docs/content", params={"source": source, "user_id": "default"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["content"] == content
        assert data["encoding"] == "text"
        assert data["truncated"] is False
        assert marker in data["tags"]
        assert "knowledge/" in data["s3_path"]

        # pdf fetch returns extracted text (Agent-readable)
        fpdf = pytest.importorskip("fpdf")
        pdf = fpdf.FPDF()
        pdf.add_page()
        pdf.set_font("helvetica", size=12)
        pdf.multi_cell(0, 10, f"pdf fetch check {marker}")
        pdf_source = f"fetch-{marker}.pdf"
        client.post(
            "/knowledge/docs",
            json={
                "source": pdf_source,
                "user_id": "default",
                "content_base64": base64.b64encode(bytes(pdf.output())).decode("ascii"),
            },
        )
        resp = client.get("/knowledge/docs/content", params={"source": pdf_source, "user_id": "default"})
        assert resp.status_code == 200
        assert f"pdf fetch check {marker}" in resp.json()["content"]
        assert resp.json()["encoding"] == "binary(pdf→text)"

        # Unknown source → 404
        resp = client.get("/knowledge/docs/content", params={"source": f"none-{_uid()}.md", "user_id": "default"})
        assert resp.status_code == 404


class TestImportValidation:
    def test_missing_content(self, client):
        resp = client.post(
            "/knowledge/docs",
            json={
                "source": "x.md",
                "user_id": "default",
            },
        )
        assert resp.status_code == 400

    def test_bad_base64(self, client):
        resp = client.post(
            "/knowledge/docs",
            json={
                "source": "x.pdf",
                "user_id": "default",
                "content_base64": "!!!not-base64!!!",
            },
        )
        assert resp.status_code == 400

    def test_infer_mode_endpoint_tolerates(self):
        """infer mode depends on LLM gateway: 200 if reachable, 500 if offline/auth failure; endpoint itself must tolerate"""
        tolerant_client = TestClient(app, raise_server_exceptions=False)
        resp = tolerant_client.post(
            "/knowledge/docs",
            json={
                "source": f"infer-{_uid()}.md",
                "user_id": "default",
                "content": "网关超时 47 秒。",
                "infer": True,
            },
        )
        assert resp.status_code in [200, 500]
