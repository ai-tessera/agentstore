"""REST API integration tests

Tests all AgentStore REST API endpoints.
"""

import os

import pytest

pytestmark = pytest.mark.integration
from fastapi.testclient import TestClient

# Set test config path (before importing app)
os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from api_server import app


@pytest.fixture
def client():
    return TestClient(app)


class TestHealth:
    def test_health(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["service"] == "agentstore"


class TestMem0CompatEndpoints:
    """Mem0 v3/v1 compatible endpoint tests"""

    def test_add_memories_endpoint_exists(self, client):
        resp = client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": "test"}],
                "user_id": "u1",
                "infer": False,
            },
        )
        assert resp.status_code in [200, 422, 500]

    def test_search_endpoint_exists(self, client):
        resp = client.post(
            "/v3/memories/search/",
            json={
                "query": "test",
                "user_id": "u1",
            },
        )
        assert resp.status_code in [200, 422, 500]

    def test_list_memories_endpoint_exists(self, client):
        resp = client.post("/v3/memories/", json={"user_id": "u1"})
        assert resp.status_code in [200, 422, 500]

    def test_get_memory_endpoint_exists(self, client):
        resp = client.get("/v1/memories/test-id/")
        assert resp.status_code in [200, 404, 500]

    def test_delete_memory_endpoint_exists(self, client):
        resp = client.delete("/v1/memories/test-id/")
        assert resp.status_code in [200, 404, 500]

    def test_memory_history_endpoint_exists(self, client):
        resp = client.get("/v1/memories/test-id/history/")
        assert resp.status_code in [200, 500]

    def test_update_memory_endpoint_exists(self, client):
        resp = client.put("/v1/memories/test-id/", json={"text": "updated"})
        assert resp.status_code in [200, 500]

    def test_delete_all_memories_endpoint_exists(self, client):
        resp = client.delete("/v1/memories/", params={"user_id": "u1"})
        assert resp.status_code in [200, 500]

    def test_delete_all_memories_forwards_scope(self, client, monkeypatch):
        import api_server

        calls = {}

        class _FakeService:
            async def delete_all_memories(self, **kwargs):
                calls.update(kwargs)
                return 3

        async def _fake_get_service():
            return _FakeService()

        monkeypatch.setattr(api_server, "get_service", _fake_get_service)
        resp = client.delete(
            "/v1/memories/",
            params={
                "user_id": "u1",
                "app_id": "proj-a",
                "run_id": "ses-1",
                "agent_id": "agent-x",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["deleted"] == 3
        assert calls == {
            "user_id": "u1",
            "app_id": "proj-a",
            "run_id": "ses-1",
            "agent_id": "agent-x",
        }


class TestSessionHistoryFallback:
    """session show fallback: read from sync export.json when recall/ has no record (p6 legacy gap fix)"""

    def test_synced_only_session_readable(self, client):
        import json
        from pathlib import Path

        sid = f"ses_fallback_{id(self)}"
        root = Path("/tmp/agentstore-test-data")
        sdir = root / "sessions" / "default" / sid
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "export.json").write_text(
            json.dumps(
                {
                    "info": {"id": sid, "directory": "/work/x"},
                    "messages": [
                        {
                            "info": {"role": "user"},
                            "parts": [
                                {"type": "text", "text": "同步来的问题"},
                                {"type": "reasoning", "text": "不应出现"},
                            ],
                        },
                        {
                            "info": {"role": "assistant"},
                            "parts": [
                                {
                                    "type": "tool",
                                    "tool": "bash",
                                    "state": {"status": "completed", "input": {}, "output": "x"},
                                },
                                {"type": "text", "text": "同步来的回答"},
                            ],
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        resp = client.get(f"/sessions/{sid}", params={"user_id": "default"})
        assert resp.status_code == 200
        msgs = resp.json()["messages"]
        assert len(msgs) == 2
        assert msgs[0] == {"role": "user", "content": "同步来的问题"}
        # tool/reasoning parts excluded from history
        assert msgs[1]["content"] == "同步来的回答"  # tool/reasoning parts excluded from history

    def test_missing_session_returns_empty(self, client):
        resp = client.get("/sessions/ses_nonexistent_xyz", params={"user_id": "default"})
        assert resp.status_code == 200
        assert resp.json()["messages"] == []


class TestMem0PlatformCompat:
    """Mem0 platform compatible endpoints (for @agentstore/opencode-plugin reusing mem0ai SDK)"""

    def test_ping(self, client):
        resp = client.get("/v1/ping/")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    def test_event_status_stub(self, client):
        resp = client.get("/v1/event/any-event-id/")
        assert resp.status_code == 200
        assert resp.json()["status"] == "completed"

    def test_list_entities(self, client):
        import uuid

        app_id = f"entities-test-{uuid.uuid4().hex[:8]}"
        add = client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": "entity list fixture"}],
                "user_id": "u1",
                "app_id": app_id,
                "infer": False,
            },
        )
        assert add.status_code == 200

        resp = client.get("/v1/entities/")
        assert resp.status_code == 200
        data = resp.json()
        assert {"count", "page", "page_size", "results", "next", "previous"} <= set(data)
        assert data["count"] == len(data["results"])
        row = next((r for r in data["results"] if r["type"] == "app" and r["name"] == app_id), None)
        assert row is not None
        assert row["id"] == app_id
        assert row["totalMemories"] >= 1

        p1 = client.get("/v1/entities/", params={"page": 1, "page_size": 1}).json()
        p2 = client.get("/v1/entities/", params={"page": 2, "page_size": 1}).json()
        assert p1["count"] == p2["count"] == data["count"]
        assert len(p1["results"]) == 1
        assert p1["results"] != p2["results"]
        assert p1["next"] == 2 and p1["previous"] is None
        assert p2["previous"] == 1


class TestArtifacts:
    """Artifact endpoint tests (_index pointer scheme)"""

    def test_get_artifact_not_found(self, client):
        resp = client.get("/artifacts/art-nonexist/")
        assert resp.status_code == 404

    def test_list_artifacts_endpoint_exists(self, client):
        resp = client.get("/artifacts", params={"user_id": "u1"})
        assert resp.status_code in [200, 500]
        if resp.status_code == 200:
            assert "artifacts" in resp.json()

    def test_save_and_get_artifact_roundtrip(self, client):
        save = client.post(
            "/artifacts",
            json={
                "content": "def quicksort(xs): return xs",
                "type": "code",
                "session_id": "test-s1",
                "user_id": "u1",
                "description": "测试工件",
            },
        )
        assert save.status_code == 200
        artifact_id = save.json()["artifact_id"]

        got = client.get(f"/artifacts/{artifact_id}/")
        assert got.status_code == 200
        data = got.json()
        assert data["artifact_id"] == artifact_id
        assert data["type"] == "code"
        assert data["session_id"] == "test-s1"
        assert data["user_id"] == "default"  # Identity normalization
        assert data.get("origin_user_id") == "u1"  # Request user_id preserved
        assert "quicksort" in (data.get("content") or "")

        listed = client.get("/artifacts", params={"user_id": "u1", "session_id": "test-s1"})
        assert listed.status_code == 200
        assert any(a["artifact_id"] == artifact_id for a in listed.json()["artifacts"])

    def test_binary_artifact_roundtrip(self, client):
        """Binary artifact: content_base64 upload → encoding=binary → content_base64 download roundtrip"""
        import base64

        raw = b"PK\x03\x04\x14\x00\x06\x00" + bytes(range(256))  # pptx/zip-like binary
        save = client.post(
            "/artifacts",
            json={
                "content_base64": base64.b64encode(raw).decode("ascii"),
                "type": "pptx",
                "session_id": "test-bin",
                "user_id": "u1",
            },
        )
        assert save.status_code == 200
        body = save.json()
        assert body["size_bytes"] == len(raw)
        assert body["content"] is None  # Binary not embedded in model
        artifact_id = body["artifact_id"]

        got = client.get(f"/artifacts/{artifact_id}/")
        assert got.status_code == 200
        data = got.json()
        assert data["encoding"] == "binary"
        assert base64.b64decode(data["content_base64"]) == raw

    def test_save_artifact_requires_content(self, client):
        resp = client.post(
            "/artifacts",
            json={
                "type": "text",
                "session_id": "s1",
                "user_id": "u1",
            },
        )
        assert resp.status_code == 400

    def test_multipart_upload_text_roundtrip(self, client):
        """Multipart upload text artifact → download raw content match"""
        file_content = "# Hello AgentStore\n这是测试内容"
        files = {"file": ("test.md", file_content.encode("utf-8"), "text/plain")}
        data = {"session_id": "test-multipart", "user_id": "u1", "type": "md"}
        resp = client.post("/artifacts/upload", data=data, files=files)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["artifact_id"].startswith("art-")
        assert body["type"] == "md"
        assert body["size_bytes"] == len(file_content.encode("utf-8"))

        content_resp = client.get(f"/artifacts/{body['artifact_id']}/content")
        assert content_resp.status_code == 200
        assert content_resp.text == file_content

    def test_multipart_upload_binary_roundtrip(self, client):
        """Multipart upload binary → download bytes identical"""
        raw = bytes([i % 256 for i in range(512)])
        files = {"file": ("logo.png", raw, "image/png")}
        data = {"session_id": "test-multipart", "user_id": "u1"}
        resp = client.post("/artifacts/upload", data=data, files=files)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["type"] == "png"  # Inferred from filename extension
        assert body["size_bytes"] == len(raw)

        content_resp = client.get(f"/artifacts/{body['artifact_id']}/content")
        assert content_resp.status_code == 200
        assert content_resp.content == raw
        assert content_resp.headers.get("content-type") == "image/png"

    def test_get_content_mime_from_extension(self, client):
        """GET /content Content-Type maps correctly by extension"""
        save = _save_text_artifact(client, type="json", content="{}")
        aid = save.json()["artifact_id"]
        resp = client.get(f"/artifacts/{aid}/content")
        assert resp.status_code == 200
        assert resp.headers.get("content-type", "").startswith("application/json")

        save2 = _save_text_artifact(client, type="html", content="<p>Hi</p>")
        aid2 = save2.json()["artifact_id"]
        resp2 = client.get(f"/artifacts/{aid2}/content")
        assert resp2.status_code == 200
        assert resp2.headers.get("content-type", "").startswith("text/html")

    def test_delete_artifact_roundtrip(self, client):
        aid = _save_text_artifact(client, content="temp").json()["artifact_id"]
        del_resp = client.delete(f"/artifacts/{aid}")
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] is True

        get_resp = client.get(f"/artifacts/{aid}/")
        assert get_resp.status_code == 404

        content_resp = client.get(f"/artifacts/{aid}/content")
        assert content_resp.status_code == 404

    def test_delete_artifact_not_found(self, client):
        resp = client.delete("/artifacts/art-nonexist")
        assert resp.status_code == 404

    def test_upload_missing_session_id(self, client):
        files = {"file": ("test.txt", b"hello", "text/plain")}
        resp = client.post("/artifacts/upload", data={}, files=files)
        assert resp.status_code == 422

    def test_artifact_metadata_update_and_metadata_only_list(self, client):
        import time
        import uuid

        session = f"meta-{uuid.uuid4().hex[:8]}"
        save = client.post(
            "/artifacts",
            json={
                "content": "metadata test content",
                "type": "md",
                "session_id": session,
                "user_id": "u1",
                "filename": "/tmp/report.md",
                "description": "Q3 report",
                "tags": ["work", "q3", "work"],
            },
        )
        assert save.status_code == 200
        saved = save.json()
        aid = saved["artifact_id"]
        assert saved["filename"] == "report.md"
        assert saved["tags"] == ["q3", "work"]
        assert saved["updated_at"] == saved["created_at"]

        listed = client.get("/artifacts", params={"user_id": "u1", "session_id": session})
        assert listed.status_code == 200
        item = next(a for a in listed.json()["artifacts"] if a["artifact_id"] == aid)
        assert item["filename"] == "report.md"
        assert item["description"] == "Q3 report"
        assert item["tags"] == ["q3", "work"]
        assert item["created_at"] == saved["created_at"]
        assert item["updated_at"] == saved["updated_at"]
        assert "content" not in item
        assert "content_base64" not in item

        old_updated = saved["updated_at"]
        time.sleep(0.01)
        patched = client.patch(
            f"/artifacts/{aid}",
            json={"description": "Q4 report", "tags": ["b", "a", "b"]},
        )
        assert patched.status_code == 200
        body = patched.json()
        assert body["filename"] == "report.md"  # omitted field unchanged
        assert body["description"] == "Q4 report"
        assert body["tags"] == ["a", "b"]
        assert body["updated_at"] > old_updated

        got = client.get(f"/artifacts/{aid}").json()
        assert got["filename"] == "report.md"
        assert got["description"] == "Q4 report"
        assert got["tags"] == ["a", "b"]
        assert got["updated_at"] == body["updated_at"]
        assert got["content"] == "metadata test content"

        cleared = client.patch(f"/artifacts/{aid}", json={"filename": None, "tags": None})
        assert cleared.status_code == 200
        assert cleared.json()["filename"] is None
        assert cleared.json()["tags"] == []

    def test_update_artifact_not_found(self, client):
        resp = client.patch("/artifacts/art-nonexist", json={"description": "x"})
        assert resp.status_code == 404

    def test_multipart_upload_sets_filename_and_tags(self, client):
        files = {"file": ("quarterly report.pdf", b"%PDF-1.4", "application/pdf")}
        data = {
            "session_id": "test-multipart-meta",
            "user_id": "u1",
            "type": "pdf",
            "description": "Q3",
            "tags": "finance, q3",
        }
        resp = client.post("/artifacts/upload", data=data, files=files)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["filename"] == "quarterly report.pdf"
        assert body["tags"] == ["finance", "q3"]

    def test_list_artifacts_pagination(self, client):
        import uuid

        session = f"page-{uuid.uuid4().hex[:8]}"
        ids = []
        for i in range(5):
            save = client.post(
                "/artifacts",
                json={
                    "content": f"page content {i}",
                    "type": "txt",
                    "session_id": session,
                    "user_id": "u1",
                    "filename": f"note-{i}.txt",
                },
            )
            assert save.status_code == 200
            ids.append(save.json()["artifact_id"])

        page1 = client.get("/artifacts", params={"user_id": "u1", "session_id": session, "page": 1, "page_size": 2})
        page2 = client.get("/artifacts", params={"user_id": "u1", "session_id": session, "page": 2, "page_size": 2})
        page3 = client.get("/artifacts", params={"user_id": "u1", "session_id": session, "page": 3, "page_size": 2})
        assert page1.status_code == page2.status_code == page3.status_code == 200
        b1, b2, b3 = page1.json(), page2.json(), page3.json()
        assert b1["total"] == b2["total"] == b3["total"] == 5
        assert (b1["page"], b1["page_size"]) == (1, 2)
        assert (b2["page"], b2["page_size"]) == (2, 2)
        assert len(b1["artifacts"]) == len(b2["artifacts"]) == 2
        assert len(b3["artifacts"]) == 1
        seen = [a["artifact_id"] for b in (b1, b2, b3) for a in b["artifacts"]]
        assert len(seen) == len(set(seen)) == 5
        assert set(seen) == set(ids)
        assert all("content" not in a and "content_base64" not in a for b in (b1, b2, b3) for a in b["artifacts"])

    def test_list_artifacts_rejects_bad_pagination(self, client):
        assert client.get("/artifacts", params={"user_id": "u1", "page_size": 0}).status_code == 422
        assert client.get("/artifacts", params={"user_id": "u1", "page": 0}).status_code == 422

    def test_legacy_index_metadata_fallback(self, client):
        import json
        from pathlib import Path

        save = _save_text_artifact(client, content="legacy", session_id="legacy-meta", type="pdf")
        aid = save.json()["artifact_id"]
        index_path = Path("/tmp/agentstore-test-data/artifacts/_index") / f"{aid}.json"
        index = json.loads(index_path.read_text())
        created = index["created_at"]
        index.pop("filename", None)
        index.pop("tags", None)
        index.pop("updated_at", None)
        index["description"] = "auto-captured artifact: /tmp/legacy-report.pdf"
        index_path.write_text(json.dumps(index))

        got = client.get(f"/artifacts/{aid}").json()
        assert got["filename"] == "legacy-report.pdf"
        assert got["tags"] == []
        assert got["updated_at"] == created

        listed = client.get("/artifacts", params={"user_id": "u1", "session_id": "legacy-meta"}).json()
        item = next(a for a in listed["artifacts"] if a["artifact_id"] == aid)
        assert item["filename"] == "legacy-report.pdf"
        assert item["tags"] == []
        assert item["updated_at"] == created


def _save_text_artifact(client, content="def foo(): pass", user_id="u1", session_id="test-s1", type="code"):
    return client.post(
        "/artifacts",
        json={
            "content": content,
            "type": type,
            "session_id": session_id,
            "user_id": user_id,
        },
    )


class TestAgentStoreExtensions:
    """AgentStore extension endpoint tests"""

    def test_save_session_messages_endpoint_exists(self, client):
        resp = client.post(
            "/sessions/test-sid/messages",
            json={
                "user_id": "u1",
                "messages": [{"role": "user", "content": "test"}],
                "infer": False,
            },
        )
        assert resp.status_code in [200, 422, 500]

    def test_get_session_endpoint_exists(self, client):
        resp = client.get("/sessions/test-sid", params={"user_id": "u1"})
        assert resp.status_code in [200, 422, 500]

    def test_list_sessions_endpoint_exists(self, client):
        resp = client.get("/sessions", params={"user_id": "u1"})
        assert resp.status_code in [200, 422, 500]

    def test_save_artifact_endpoint_exists(self, client):
        resp = client.post(
            "/artifacts",
            json={
                "content": "print(1)",
                "type": "code",
                "session_id": "s1",
                "user_id": "u1",
            },
        )
        assert resp.status_code in [200, 422, 500]

    def test_get_artifact_endpoint_exists(self, client):
        resp = client.get("/artifacts/test-id")
        assert resp.status_code in [200, 404, 500]


def test_add_upstream_error_returns_502_json(client, monkeypatch):
    """Upstream error (LLM gateway rejection etc.) → 502 + JSON detail (no longer bare 500 plain text)"""
    from agentstore.memory_service import MemoryService

    async def _boom(*a, **kw):
        raise Exception("LLM extraction failed: Error code: 400 - 请求参数超出合法范围")

    monkeypatch.setattr(MemoryService, "add_messages", _boom)
    resp = client.post(
        "/v3/memories/add/", json={"messages": [{"role": "user", "content": "x"}], "user_id": "t", "infer": True}
    )
    assert resp.status_code == 502
    assert "请求参数超出合法范围" in resp.json()["detail"]


def test_add_returns_created_memory_ids(client):
    """Plan A: add response results filled with real memory objects (id+memory), directly gettable after creation (fixes session_id confusion)

    Text includes unique marker: shared /tmp test DB may sweep duplicate text after N2 writes.
    """
    import uuid as _uuid

    text = f"方案A验证：返回创建的记忆ID {_uuid.uuid4().hex[:8]}"
    resp = client.post(
        "/v3/memories/add/",
        json={
            "messages": [{"role": "user", "content": text}],
            "user_id": "test_user",
            "infer": False,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["memories_created"] >= 1
    assert len(data["results"]) >= 1
    mid = data["results"][0]["id"]
    assert mid
    got = client.get(f"/v1/memories/{mid}/", params={"user_id": "test_user"})
    assert got.status_code == 200
    assert "方案A验证" in got.json()["memory"]


def test_mem_list_sorted_by_created_at_ascending(client):
    """T1: mem list sorted by created_at ascending (newest at tail)"""
    import uuid as _uuid

    marker = _uuid.uuid4().hex[:8]
    ids = []
    for i in range(2):
        resp = client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": f"排序验证{marker}第{i}条"}],
                "user_id": "test_user",
                "infer": False,
            },
        )
        ids.append(resp.json()["results"][0]["id"])
    listing = client.post("/v3/memories/", json={"user_id": "test_user"}).json()["results"]
    pos = {r["id"]: idx for idx, r in enumerate(listing)}
    assert pos[ids[0]] < pos[ids[1]], "先创建的记忆应排在后创建之前（正序，最新在尾部）"


def test_session_cascade_delete(client):
    """T2: DELETE /sessions/{sid} cascade deletes memories + recall objects"""
    import uuid as _uuid

    sid = f"sess-del-{_uuid.uuid4().hex[:8]}"
    resp = client.post(
        "/v3/memories/add/",
        json={
            "messages": [{"role": "user", "content": f"级联删除验证 {sid}"}],
            "user_id": "test_user",
            "session_id": sid,
            "infer": False,
        },
    )
    assert resp.status_code == 200
    mid = resp.json()["results"][0]["id"]
    # Pre: memory and recall objects both exist
    assert client.get(f"/v1/memories/{mid}/").status_code == 200
    hist = client.get(f"/sessions/{sid}", params={"user_id": "default"}).json()
    assert len(hist["messages"]) == 1

    deleted = client.delete(f"/sessions/{sid}", params={"user_id": "default"}).json()
    assert deleted["deleted_memories"] >= 1
    assert deleted["deleted_objects"] >= 1

    # Post: memory 404, session messages cleared
    assert client.get(f"/v1/memories/{mid}/").status_code == 404
    hist = client.get(f"/sessions/{sid}", params={"user_id": "default"}).json()
    assert hist["messages"] == []


def test_recall_merges_multi_chunk_writes(client):
    """Recall archive merge: same session multi-chunk writes should preserve all data (fixes overwrite defect)

    Previously add_messages used overwrite=True for recall/messages.json, so when the importer
    posted large sessions in 50-msg chunks, recall only had the last chunk. History tests didn't
    catch this because all test cases were "one session one write", never covered "same session multi-write" path.
    """
    import uuid as _uuid

    sid = f"sess-merge-{_uuid.uuid4().hex[:8]}"
    c1 = [{"role": "user", "content": f"分片一 {sid}"}]
    c2 = [{"role": "assistant", "content": f"分片二 {sid}"}, {"role": "user", "content": f"分片三 {sid}"}]

    r1 = client.post(f"/sessions/{sid}/messages", json={"user_id": "default", "messages": c1, "infer": False})
    assert r1.status_code == 200
    r2 = client.post(f"/sessions/{sid}/messages", json={"user_id": "default", "messages": c2, "infer": False})
    assert r2.status_code == 200

    hist = client.get(f"/sessions/{sid}", params={"user_id": "default"}).json()
    contents = [m["content"] for m in hist["messages"]]
    assert contents == [c1[0]["content"], c2[0]["content"], c2[1]["content"]], (
        "Chunks should fully merge preserving order"
    )

    # Retry last chunk: idempotent skip, no duplicates
    r3 = client.post(f"/sessions/{sid}/messages", json={"user_id": "default", "messages": c2, "infer": False})
    assert r3.status_code == 200
    hist = client.get(f"/sessions/{sid}", params={"user_id": "default"}).json()
    assert len(hist["messages"]) == 3, "Retry last chunk must not duplicate append"


def test_add_messages_writes_meta(client):
    """add_messages first write generates meta.json (title=first user message, subsequent writes don't overwrite)"""
    import uuid as _uuid

    sid = f"sess-meta-{_uuid.uuid4().hex[:8]}"
    payload = {
        "user_id": "default",
        "messages": [
            {"role": "assistant", "content": "准备就绪"},
            {"role": "user", "content": f"分析主题 {sid}"},
        ],
        "infer": False,
    }
    r1 = client.post(f"/sessions/{sid}/messages", json=payload)
    assert r1.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s = next(s for s in sessions if s["session_id"] == sid)
    assert s["title"] == f"分析主题 {sid}", "title should be first role=user message (not first assistant)"
    assert s["message_count"] == 2
    assert s["created_at"] is not None and s["updated_at"] is not None, "First write should generate timestamp fields"
    first_created = s["created_at"]
    assert s["updated_at"] >= first_created

    # Subsequent writes do not overwrite existing title/created_at (session identity anchored by first user message),
    # message_count/updated_at refresh each write
    r2 = client.post(
        f"/sessions/{sid}/messages",
        json={"user_id": "default", "messages": [{"role": "user", "content": "追加问题"}], "infer": False},
    )
    assert r2.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s = next(s for s in sessions if s["session_id"] == sid)
    assert s["title"] == f"分析主题 {sid}", "title must not be overwritten by subsequent chunks"
    assert s["message_count"] == 3
    assert s["created_at"] == first_created, "created_at must not change after first anchor"
    assert s["updated_at"] >= first_created, "updated_at should refresh each write"


def test_session_messages_metadata_source_passthrough(client):
    """POST /sessions/{sid}/messages forwards metadata.source to meta.json agent anchoring (W5a):
    first write anchors agent, later writes with different source do not overwrite, None leaves untouched"""
    import uuid as _uuid

    sid = f"sess-meta-src-{_uuid.uuid4().hex[:8]}"
    r1 = client.post(
        f"/sessions/{sid}/messages",
        json={
            "user_id": "default",
            "messages": [{"role": "user", "content": "codex session"}],
            "infer": False,
            "metadata": {"source": "codex"},
        },
    )
    assert r1.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s = next(s for s in sessions if s["session_id"] == sid)
    assert s.get("agent") == "codex", "metadata.source must anchor session agent on first write"

    r2 = client.post(
        f"/sessions/{sid}/messages",
        json={
            "user_id": "default",
            "messages": [{"role": "user", "content": "second chunk"}],
            "infer": False,
            "metadata": {"source": "opencode"},
        },
    )
    assert r2.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s = next(s for s in sessions if s["session_id"] == sid)
    assert s.get("agent") == "codex", "first-write agent must not be overwritten by later source"

    sid2 = f"sess-meta-src-{_uuid.uuid4().hex[:8]}"
    r3 = client.post(
        f"/sessions/{sid2}/messages",
        json={"user_id": "default", "messages": [{"role": "user", "content": "no meta"}], "infer": False},
    )
    assert r3.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s2 = next(s for s in sessions if s["session_id"] == sid2)
    assert not s2.get("agent"), "no metadata must leave agent unset"


def test_list_sessions_sorted_by_updated_at(client):
    """session list sorted by updated_at oldest-to-newest (latest at end); sessions without meta placed at end"""
    import uuid as _uuid

    tag = _uuid.uuid4().hex[:8]
    sid_old = f"sess-sort-old-{tag}"
    sid_new = f"sess-sort-new-{tag}"
    for sid in (sid_old, sid_new):  # Sequential writes ensure updated_at is increasing
        r = client.post(
            f"/sessions/{sid}/messages",
            json={"user_id": "default", "messages": [{"role": "user", "content": f"排序验证 {sid}"}], "infer": False},
        )
        assert r.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    ids = [s["session_id"] for s in sessions]
    assert ids.index(sid_old) < ids.index(sid_new), "Should be sorted oldest to newest by last modified time"
    # Sessions without updated_at fallback-sorted to the end
    with_ts = [s for s in sessions if s["updated_at"] is not None]
    without_ts = [s for s in sessions if s["updated_at"] is None]
    if with_ts and without_ts:
        assert ids.index(with_ts[-1]["session_id"]) < ids.index(without_ts[0]["session_id"])


def test_list_sessions_missing_meta_graceful(client):
    """Existing sessions without meta.json return title=None without crashing"""
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    for s in sessions:
        assert "session_id" in s
        assert "title" in s  # Field always present (can be None)


def test_session_time_hints(client):
    """session_created_at/session_updated_at: history import uses source real timestamps to anchor meta.json

    - First write: created_at/updated_at use provided source timestamps, not import time
    - Subsequent writes: created_at anchored, not overwritten by new hints
    - updated_at non-reverting: ignore earlier hints when a later timestamp already exists
    """
    import uuid as _uuid

    sid = f"sess-timehint-{_uuid.uuid4().hex[:8]}"
    t_created = 1700000000.0  # 2023-11-14, source real creation time
    t_updated = 1700001000.0

    r1 = client.post(
        f"/sessions/{sid}/messages",
        json={
            "user_id": "default",
            "messages": [{"role": "user", "content": f"历史会话 {sid}"}],
            "infer": False,
            "session_created_at": t_created,
            "session_updated_at": t_updated,
        },
    )
    assert r1.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s = next(s for s in sessions if s["session_id"] == sid)
    assert s["created_at"] == t_created, "First write should anchor source creation time, not import time"
    assert s["updated_at"] == t_updated

    # Second chunk with different hint: created_at anchored unchanged; later updated hint takes effect
    r2 = client.post(
        f"/sessions/{sid}/messages",
        json={
            "user_id": "default",
            "messages": [{"role": "user", "content": "第二片"}],
            "infer": False,
            "session_created_at": t_created + 9999,
            "session_updated_at": t_updated + 500,
        },
    )
    assert r2.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s = next(s for s in sessions if s["session_id"] == sid)
    assert s["created_at"] == t_created, "created_at must not be overwritten by hints after first anchor"
    assert s["updated_at"] == t_updated + 500

    # Third chunk with earlier updated hint: must not revert
    r3 = client.post(
        f"/sessions/{sid}/messages",
        json={
            "user_id": "default",
            "messages": [{"role": "user", "content": "第三片"}],
            "infer": False,
            "session_updated_at": t_updated,
        },
    )
    assert r3.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s = next(s for s in sessions if s["session_id"] == sid)
    assert s["updated_at"] == t_updated + 500, "Existing later updated_at must not be reverted by earlier hint"


def test_mem_list_pagination(client):
    """POST /v3/memories/ pagination: page/page_size slicing + total; no params for full backward compat"""
    import uuid as _uuid

    marker = _uuid.uuid4().hex[:8]
    for i in range(3):
        client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": f"分页验证{marker}第{i}条"}],
                "user_id": "test_user",
                "infer": False,
            },
        )
    # Server-side pagination: page_size=2 → page 1 has 2 items, page 2 has marked memories
    p1 = client.post("/v3/memories/", json={"user_id": "test_user", "page": 1, "page_size": 2}).json()
    assert p1["page"] == 1 and p1["page_size"] == 2
    assert len(p1["results"]) == 2
    total = p1["count"]
    p2 = client.post("/v3/memories/", json={"user_id": "test_user", "page": 2, "page_size": 2}).json()
    assert len(p2["results"]) >= 1
    # Slices have no overlap
    ids1 = {r["id"] for r in p1["results"]}
    ids2 = {r["id"] for r in p2["results"]}
    assert not ids1 & ids2
    # No pagination params → full backward compat (count matches)
    full = client.post("/v3/memories/", json={"user_id": "test_user"}).json()
    assert full["count"] == total


def test_mem_list_pagination_query_params(client):
    """POST /v3/memories/ accepts page/page_size as URL query params (mem0 JS/Python SDKs
    send them this way; silently ignoring them caused a full-pool pull per paginated call).
    Envelope must be identical to the body-param path."""
    q = client.post("/v3/memories/?page=1&page_size=1", json={"user_id": "test_user"}).json()
    assert q["page"] == 1 and q["page_size"] == 1
    assert len(q["results"]) <= 1 and q["count"] >= 1
    body = client.post("/v3/memories/", json={"user_id": "test_user", "page": 1, "page_size": 1}).json()
    assert body["page"] == q["page"] and body["page_size"] == q["page_size"] and body["count"] == q["count"]


def test_mem_list_pagination_query_invalid_400(client):
    """Non-numeric query params must fail with 400, not an unhandled ValueError (F3)."""
    r = client.post("/v3/memories/?page_size=abc", json={"user_id": "test_user"})
    assert r.status_code == 400


def test_mem_list_pagination_query_precedence(client):
    """Query params take precedence over body (F3/F5 contract)."""
    r = client.post(
        "/v3/memories/?page=1&page_size=1",
        json={"user_id": "test_user", "page": 2, "page_size": 50},
    ).json()
    assert r["page"] == 1 and r["page_size"] == 1


def test_exact_hash_dedup_on_write(client):
    """N2: duplicate text writes cleaned up by post-write sweep (keep earliest), search returns no duplicates"""
    import uuid as _uuid

    text = f"同文去重验证 {_uuid.uuid4().hex[:8]}"
    r1 = client.post(
        "/v3/memories/add/",
        json={"messages": [{"role": "user", "content": text}], "user_id": "test_user", "infer": False},
    ).json()
    r2 = client.post(
        "/v3/memories/add/",
        json={"messages": [{"role": "user", "content": text}], "user_id": "test_user", "infer": False},
    ).json()
    assert r2["duplicates_removed"] >= 1, "Second identical write should trigger sweep and remove duplicates"

    # Only one occurrence of this text in listing
    listing = client.post("/v3/memories/", json={"user_id": "test_user"}).json()["results"]
    assert len([r for r in listing if r.get("memory") == text]) == 1
    # The earliest one is kept
    assert r1["results"][0]["id"] in {r["id"] for r in listing}


class TestMetadataPassthrough:
    """mem0 SDK metadata passthrough fix: session_id/type/source no longer lost"""

    def test_session_id_from_metadata(self, client):
        """metadata.session_id should be extracted as session ID, not auto-generated as a new session"""
        import uuid as _uuid

        real_sid = f"ses-meta-{_uuid.uuid4().hex[:8]}"
        r = client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": "测试 metadata session_id"}],
                "user_id": "default",
                "infer": False,
                "metadata": {"session_id": real_sid, "source": "opencode", "type": "task_learning"},
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["session_id"] == real_sid, "Should use session_id from metadata, not auto-generated"

        # Session actually created under specified ID
        hist = client.get(f"/sessions/{real_sid}", params={"user_id": "default"}).json()
        assert len(hist["messages"]) == 1

    def test_metadata_fields_merged_into_memory(self, client):
        """Metadata fields like type/source/confidence should be merged into memory metadata"""
        import uuid as _uuid

        tag = _uuid.uuid4().hex[:8]
        r = client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": f"metadata合并验证 {tag}"}],
                "user_id": "test_user",
                "infer": False,
                "metadata": {
                    "source": "opencode",
                    "type": "artifact_event",
                    "confidence": 0.7,
                    "branch": "main",
                    "files": ["src/foo.py"],
                },
            },
        )
        assert r.status_code == 200
        results = r.json().get("results", [])
        assert len(results) >= 1
        mem = client.get(f"/v1/memories/{results[0]['id']}/").json()
        meta = mem.get("metadata", {})
        assert meta.get("source") == "opencode", "Request source should override default agentstore"
        assert meta.get("type") == "artifact_event", "Request type should override default memory"
        assert meta.get("confidence") == 0.7
        assert meta.get("branch") == "main"
        assert meta.get("files") == ["src/foo.py"]

    def test_internal_keys_not_overridable(self, client):
        """metadata.session_id does not affect already-resolved session_id (service-layer authoritative)"""
        import uuid as _uuid

        tag = _uuid.uuid4().hex[:8]
        r = client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": f"内部键保护 {tag}"}],
                "user_id": "test_user",
                "session_id": f"top-level-{tag}",  # Top-level session_id present
                "infer": False,
                "metadata": {"session_id": f"evil-{tag}", "refs": ["evil"]},
            },
        )
        assert r.status_code == 200
        body = r.json()
        # Top-level session_id wins; metadata.session_id must not override
        assert body["session_id"] == f"top-level-{tag}"


class TestSearchFiltersValidation:
    """F6 #17: filters boundary validation — illegal nesting gets 400 JSON (not bare 500), valid forms unaffected"""

    def test_nested_metadata_filter_400(self, client):
        resp = client.post(
            "/v3/memories/search/",
            json={"query": "规则", "user_id": "u1", "filters": {"metadata": {"type": "rule"}}},
        )
        assert resp.status_code == 400
        body = resp.json()  # Must be JSON not bare text
        assert "nested keys" in body["detail"]

    def test_legit_filters_not_rejected(self, client):
        # Flat fields / AND combinations / operator dicts are all valid forms (must not 400)
        for filters in (
            {"type": "rule"},
            {"AND": [{"type": "rule"}, {"user_id": "u1"}]},
            {"created_at": {"gte": 1}},
        ):
            resp = client.post(
                "/v3/memories/search/",
                json={"query": "规则", "user_id": "u1", "filters": filters},
            )
            assert resp.status_code != 400, f"Legit filters falsely rejected: {filters} → {resp.text[:200]}"

    def test_validate_filters_unit(self):
        from api_server import _validate_filters

        _validate_filters({"AND": [{"type": "rule"}]})  # No exception = pass
        _validate_filters({"score": {"gte": 0.5}})
        with pytest.raises(Exception):
            _validate_filters({"metadata": {"type": "rule"}})
        with pytest.raises(Exception):
            _validate_filters({"AND": "not-a-list"})


def test_session_agent_dimension(client):
    """pland #37: session meta.json records agent from metadata.source; anchored, never overwritten by None"""
    import uuid as _uuid

    tag = _uuid.uuid4().hex[:8]
    sid = f"sess-agent-{tag}"
    r = client.post(
        "/v3/memories/add/",
        json={
            "user_id": "default",
            "messages": [{"role": "user", "content": "zl 侧产生的会话"}],
            "infer": False,
            "metadata": {"source": "zl", "session_id": sid},
        },
    )
    assert r.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s = next(x for x in sessions if x["session_id"] == sid)
    assert s["agent"] == "zl"

    # Subsequent write without source (sync/importer path) must not clobber the anchored agent
    r2 = client.post(
        f"/sessions/{sid}/messages",
        json={"user_id": "default", "messages": [{"role": "assistant", "content": "追加消息"}], "infer": False},
    )
    assert r2.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s2 = next(x for x in sessions if x["session_id"] == sid)
    assert s2["agent"] == "zl"

    # Review F1 regression: a later write with a DIFFERENT non-None source must not
    # re-attribute the session either (compaction summaries used to carry
    # source="pre-compaction", flipping the Agent column on every compacted session)
    r3 = client.post(
        "/v3/memories/add/",
        json={
            "user_id": "default",
            "messages": [{"role": "user", "content": "Session compacting. Stats: ..."}],
            "infer": False,
            "metadata": {"source": "pre-compaction", "session_id": sid},
        },
    )
    assert r3.status_code == 200
    sessions = client.get("/sessions", params={"user_id": "default"}).json()["sessions"]
    s3 = next(x for x in sessions if x["session_id"] == sid)
    assert s3["agent"] == "zl"
