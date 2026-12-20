"""Search result created_at passthrough (2026-12-17 todo F)

The opencode plugin renders a relative-age tag on injected memory lines from
created_at. The hybrid (mem0) search path used to drop it when building
MemoryItem; the keyword path keeps it nested in metadata.
"""

import os

import pytest

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService


class _FakeStorage:
    async def store(self, path, data, overwrite=False):
        return f"s3://fake/{path}"

    def open(self, path):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _cm():
            raise FileNotFoundError(path)
            yield  # pragma: no cover

        return _cm()


class _FakeMem0:
    def search(self, **_kwargs):
        return {
            "results": [
                {
                    "id": "m1",
                    "memory": "likes coffee",
                    "score": 0.9,
                    "metadata": {"type": "memory"},
                    "created_at": "2026-01-02T03:04:05+00:00",
                },
                {
                    "id": "m2",
                    "memory": "switched to tea",
                    "score": 0.8,
                    "metadata": {"type": "memory"},
                    # legacy row: no created_at
                },
            ]
        }


@pytest.fixture
def service():
    svc = MemoryService(AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"]))
    svc._memory = _FakeMem0()
    svc._storage = _FakeStorage()
    return svc


@pytest.mark.asyncio
async def test_hybrid_search_carries_created_at(service):
    """mem0 search rows keep top-level created_at through MemoryItem construction;
    rows without one stay None (plugin then omits the age tag)."""
    res = await service.search_memory("drink", "default", include_profiles=False)
    by_id = {m.id: m for m in res.results}
    assert by_id["m1"].created_at == "2026-01-02T03:04:05+00:00"
    assert by_id["m2"].created_at is None
