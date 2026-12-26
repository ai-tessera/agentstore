"""Scoped delete_all_memories: project/session deletes must not wipe the whole user."""

import types

import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService

_CONFIG = """
identity:
  user_id: default
storage:
  backend: local
  path: ./data
vector_store:
  provider: qdrant
  qdrant:
    path: /tmp/qdrant
llm:
  provider: openai
  config:
    model: test-model
    openai_base_url: http://127.0.0.1:9
    api_key: dummy
embedder:
  provider: fastembed
  config:
    model: intfloat/multilingual-e5-large
"""


class _FakeVS:
    def __init__(self, rows):
        self.rows = rows
        self.calls: list[tuple] = []

    def list(self, filters=None, top_k=None):
        self.calls.append((filters, top_k))
        return [self.rows]


class _FakeMemory:
    def __init__(self, rows):
        self.vector_store = _FakeVS(rows)
        self.deleted: list[str] = []
        self.delete_all_calls: list[dict] = []

    def get_all(self, **kwargs):
        return {"results": list(self.vector_store.rows), "total": len(self.vector_store.rows)}

    def _delete_memory(self, memory_id, existing_memory=None):
        if memory_id in self.deleted:
            raise ValueError(f"Memory with id {memory_id} not found")
        self.deleted.append(memory_id)

    def delete_all(self, **kwargs):
        self.delete_all_calls.append(kwargs)


class _FakeMemoryNoList:
    """Fallback shape: mem0 get_all lifts agent_id/run_id to the top level."""

    def __init__(self, records):
        self.vector_store = types.SimpleNamespace()
        self.records = records
        self.deleted: list[str] = []

    def get_all(self, filters=None, **_kwargs):
        uid = (filters or {}).get("user_id")
        return {"results": [r for r in self.records if r["metadata"].get("user_id") == uid]}

    def _delete_memory(self, memory_id, existing_memory=None):
        if memory_id in self.deleted:
            raise ValueError(f"Memory with id {memory_id} not found")
        self.deleted.append(memory_id)


def _row(rid, uid="default", **meta):
    meta.setdefault("user_id", uid)
    return types.SimpleNamespace(id=rid, payload=meta)


def _svc(tmp_path, monkeypatch, fake):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_CONFIG)
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    monkeypatch.setattr(svc, "_memory", fake)
    return svc


def _rows():
    return [
        _row("m1", app_id="proj-a", run_id="ses-1"),
        _row("m2", app_id="proj-a", run_id="ses-2"),
        _row("m3", app_id="proj-b", run_id="ses-1"),
        _row("m4", uid="other", app_id="proj-a", run_id="ses-1"),
        _row("m5", agent_id="agent-x"),
        # Auto-captured session rows have session_id but no run_id.
        _row("m6", app_id="proj-a", session_id="ses-1"),
    ]


@pytest.mark.asyncio
async def test_project_filter_deletes_only_that_project(tmp_path, monkeypatch):
    fake = _FakeMemory(_rows())
    svc = _svc(tmp_path, monkeypatch, fake)

    deleted = await svc.delete_all_memories("default", app_id="proj-a")

    assert deleted == 3
    assert fake.deleted == ["m1", "m2", "m6"]
    assert fake.delete_all_calls == []


@pytest.mark.asyncio
async def test_session_filter_requires_both_app_and_run(tmp_path, monkeypatch):
    fake = _FakeMemory(_rows())
    svc = _svc(tmp_path, monkeypatch, fake)

    deleted = await svc.delete_all_memories("default", app_id="proj-a", run_id="ses-1")

    assert deleted == 2
    assert fake.deleted == ["m1", "m6"]  # run_id and auto-capture session_id both match
    assert fake.delete_all_calls == []


@pytest.mark.asyncio
async def test_agent_filter_is_supported(tmp_path, monkeypatch):
    fake = _FakeMemory(_rows())
    svc = _svc(tmp_path, monkeypatch, fake)

    deleted = await svc.delete_all_memories("default", agent_id="agent-x")

    assert deleted == 1
    assert fake.deleted == ["m5"]
    assert fake.delete_all_calls == []


@pytest.mark.asyncio
async def test_unscoped_delete_keeps_mem0_wipe_semantics(tmp_path, monkeypatch):
    fake = _FakeMemory(_rows())
    svc = _svc(tmp_path, monkeypatch, fake)

    deleted = await svc.delete_all_memories("default")

    assert deleted == 5  # other user is excluded by the pool uid filter
    assert fake.delete_all_calls == [{"user_id": "default"}]
    assert fake.deleted == []


@pytest.mark.asyncio
async def test_already_deleted_row_is_idempotent(tmp_path, monkeypatch):
    fake = _FakeMemory(_rows())
    fake.deleted.append("m1")
    svc = _svc(tmp_path, monkeypatch, fake)

    deleted = await svc.delete_all_memories("default", app_id="proj-a")

    assert deleted == 2  # m1 was already gone; count reflects actual deletions
    assert fake.deleted == ["m1", "m2", "m6"]
    assert fake.delete_all_calls == []


@pytest.mark.asyncio
async def test_fallback_get_all_matches_top_level_agent_id(tmp_path, monkeypatch):
    fake = _FakeMemoryNoList(
        [
            {"id": "f1", "metadata": {"user_id": "default"}, "agent_id": "agent-x"},
            {"id": "f2", "metadata": {"user_id": "default"}, "agent_id": "agent-y"},
            {"id": "f3", "metadata": {"user_id": "other"}, "agent_id": "agent-x"},
        ]
    )
    svc = _svc(tmp_path, monkeypatch, fake)

    deleted = await svc.delete_all_memories("default", agent_id="agent-x")

    assert deleted == 1
    assert fake.deleted == ["f1"]
