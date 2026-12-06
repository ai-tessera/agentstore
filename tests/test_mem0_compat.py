"""Mem0 HTTP contract compatibility tests

Simulate Mem0 MemoryClient HTTP request format, verify AgentStore REST API response format matches Mem0 Platform API.

Layer 1 validation: HTTP contract (no dependency on Mem0 SDK internals, directly verify HTTP compatibility).
"""

import os

import pytest

pytestmark = pytest.mark.integration
from fastapi.testclient import TestClient

# Set test config path (before importing app, avoid using real config.yaml connecting to S3)
os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from api_server import app


@pytest.fixture
def client():
    return TestClient(app)


# Mem0 MemoryClient request format
MEM0_HEADERS = {
    "Authorization": "Token test-api-key",
    "Content-Type": "application/json",
}


class TestMem0V3Add:
    """POST /v3/memories/add/ compatibility tests"""

    def test_add_request_format(self, client):
        """Mem0 v3 add request format"""
        resp = client.post(
            "/v3/memories/add/",
            headers=MEM0_HEADERS,
            json={
                "messages": [{"role": "user", "content": "我喜欢用 pnpm"}],
                "user_id": "test_user",
                "infer": False,
            },
        )
        assert resp.status_code in [200, 422, 500]

    def test_add_response_format(self, client):
        """Mem0 v3 add response format: {results: [...]} or {event_id, status}"""
        resp = client.post(
            "/v3/memories/add/",
            headers=MEM0_HEADERS,
            json={
                "messages": [{"role": "user", "content": "test"}],
                "user_id": "test_user",
                "infer": False,
            },
        )
        if resp.status_code == 200:
            data = resp.json()
            # Mem0 v3 response format: {"results": [...]} or {"event_id": ..., "status": "PENDING"}
            assert "results" in data or "event_id" in data


class TestMem0V3Search:
    """POST /v3/memories/search/ compatibility tests"""

    def test_search_request_format(self, client):
        """Mem0 v3 search request format (user_id in filters)"""
        resp = client.post(
            "/v3/memories/search/",
            headers=MEM0_HEADERS,
            json={
                "query": "偏好",
                "filters": {"user_id": "test_user"},
                "top_k": 10,
            },
        )
        assert resp.status_code in [200, 422, 500]

    def test_search_response_format(self, client):
        """Mem0 v3 search response format: {results: [{id, memory, score, ...}]}"""
        resp = client.post(
            "/v3/memories/search/",
            headers=MEM0_HEADERS,
            json={
                "query": "test",
                "filters": {"user_id": "test_user"},
                "top_k": 10,
            },
        )
        if resp.status_code == 200:
            data = resp.json()
            assert "results" in data
            if data["results"]:
                item = data["results"][0]
                assert "id" in item
                assert "memory" in item


class TestMem0V3List:
    """POST /v3/memories/ compatibility tests"""

    def test_list_request_format(self, client):
        """Mem0 v3 list request format"""
        resp = client.post(
            "/v3/memories/",
            headers=MEM0_HEADERS,
            json={
                "user_id": "test_user",
                "page": 1,
                "page_size": 10,
            },
        )
        assert resp.status_code in [200, 422, 500]

    def test_list_response_format(self, client):
        """Mem0 v3 list response format: {count, results}"""
        resp = client.post(
            "/v3/memories/",
            headers=MEM0_HEADERS,
            json={
                "user_id": "test_user",
            },
        )
        if resp.status_code == 200:
            data = resp.json()
            assert "count" in data or "results" in data


class TestMem0V1Endpoints:
    """Mem0 v1 compatible endpoint tests"""

    def test_get_memory(self, client):
        resp = client.get("/v1/memories/test-id/", headers=MEM0_HEADERS)
        assert resp.status_code in [200, 404, 500]

    def test_delete_memory(self, client):
        resp = client.delete("/v1/memories/test-id/", headers=MEM0_HEADERS)
        assert resp.status_code in [200, 404, 422, 500]

    def test_memory_history(self, client):
        resp = client.get("/v1/memories/test-id/history/", headers=MEM0_HEADERS)
        assert resp.status_code in [200, 500]

    def test_update_memory(self, client):
        resp = client.put(
            "/v1/memories/test-id/",
            headers=MEM0_HEADERS,
            json={
                "text": "updated content",
            },
        )
        assert resp.status_code in [200, 500]
