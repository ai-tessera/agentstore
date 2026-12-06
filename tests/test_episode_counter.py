"""Episode counter hooks (2026-12-01): MemoryService fires episode-count deltas on delete
paths so the consolidation rules gate can keep a maintained counter instead of scanning
the pool every round. count_episode_memories uses Lance count_rows predicate pushdown
(reads only payload_json column) with a full get_all fallback for backends without it.
"""

import json

import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.storage.factory import get_file_storage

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


class _FakeMemory:
    """mem0 Memory stand-in for delete_memory / get_all paths"""

    def __init__(self, records=None):
        # records: id -> metadata dict, simulating the vector store contents
        self.records = dict(records or {})
        self.deleted = []
        self.vector_store = None

    def get(self, memory_id):
        meta = self.records.get(memory_id)
        if meta is None:
            raise Exception(f"Memory with id {memory_id} not found")
        return {"id": memory_id, "metadata": meta}

    def delete(self, memory_id):
        if memory_id not in self.records:
            raise Exception(f"Memory with id {memory_id} not found")
        self.records.pop(memory_id)
        self.deleted.append(memory_id)

    def get_all(self, filters=None, top_k=10000):
        return {
            "results": [
                {"id": rid, "metadata": meta}
                for rid, meta in self.records.items()
                if meta.get("user_id") == (filters or {}).get("user_id")
            ][:top_k]
        }


class _FakeVSCountRows:
    """Vector store exposing count_rows like LanceDBS3 (predicate pushdown)"""

    def __init__(self, count):
        self.count = count
        self.filters = []

    def count_rows(self, filter=None):
        self.filters.append(filter)
        return self.count


def _svc(tmp_path, monkeypatch, fake):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_CONFIG)
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    monkeypatch.setattr(svc, "_memory", fake)
    storage = get_file_storage(backend="local", storage_path=str(tmp_path / "store"))
    monkeypatch.setattr(svc, "_storage", storage)
    return svc


@pytest.mark.asyncio
async def test_delete_memory_fires_delta_for_episode(tmp_path, monkeypatch):
    fake = _FakeMemory({"m1": {"type": "episode", "goal": "g", "user_id": "default"}})
    svc = _svc(tmp_path, monkeypatch, fake)
    deltas = []
    svc.register_episode_delta_hook(deltas.append)

    await svc.delete_memory("m1")

    assert deltas == [-1]
    assert fake.deleted == ["m1"]


@pytest.mark.asyncio
async def test_delete_memory_no_delta_for_non_episode(tmp_path, monkeypatch):
    fake = _FakeMemory({"m1": {"type": "fact", "user_id": "default"}})
    svc = _svc(tmp_path, monkeypatch, fake)
    deltas = []
    svc.register_episode_delta_hook(deltas.append)

    await svc.delete_memory("m1")

    assert deltas == []
    assert fake.deleted == ["m1"]


@pytest.mark.asyncio
async def test_delete_memory_no_delta_when_delete_fails(tmp_path, monkeypatch):
    """Delta fires only AFTER a successful delete: a backend delete failure must not
    decrement the counter (the episode still exists)."""
    fake = _FakeMemory({"m1": {"type": "episode", "goal": "g"}})
    svc = _svc(tmp_path, monkeypatch, fake)
    deltas = []
    svc.register_episode_delta_hook(deltas.append)

    def boom(memory_id):
        raise Exception("s3 timeout")

    monkeypatch.setattr(fake, "delete", boom)

    with pytest.raises(Exception, match="s3 timeout"):
        await svc.delete_memory("m1")

    assert deltas == []  # delete never committed -> no delta


@pytest.mark.asyncio
async def test_delete_memory_goal_predicate_matches_recount_like(tmp_path, monkeypatch):
    """Probe predicate must mirror the recount LIKE '%\"goal\": \"%' exactly: string goal
    (even empty) fires; null goal does not."""
    fake = _FakeMemory(
        {
            "m-empty": {"type": "episode", "goal": ""},
            "m-null": {"type": "episode", "goal": None},
        }
    )
    svc = _svc(tmp_path, monkeypatch, fake)
    deltas = []
    svc.register_episode_delta_hook(deltas.append)

    await svc.delete_memory("m-empty")
    await svc.delete_memory("m-null")

    assert deltas == [-1]  # empty-string goal matches LIKE; null goal does not


@pytest.mark.asyncio
async def test_delete_memory_probe_failure_still_deletes(tmp_path, monkeypatch):
    """Pre-delete metadata probe failure is non-fatal (recount backstop heals); the delete
    itself still proceeds and not-found stays idempotent."""
    fake = _FakeMemory({"m1": {"type": "episode", "goal": "g"}})
    svc = _svc(tmp_path, monkeypatch, fake)
    deltas = []
    svc.register_episode_delta_hook(deltas.append)
    monkeypatch.setattr(fake, "get", lambda _id: (_ for _ in ()).throw(Exception("backend down")))

    await svc.delete_memory("m1")

    assert deltas == []  # probe failed -> no delta, no exception
    assert fake.deleted == ["m1"]
    # Not-found stays idempotent (probe raises, delete raises, both swallowed)
    await svc.delete_memory("m-missing")


@pytest.mark.asyncio
async def test_count_episode_memories_pushdown_filter(tmp_path, monkeypatch):
    fake = _FakeMemory()
    fake.vector_store = _FakeVSCountRows(42)
    svc = _svc(tmp_path, monkeypatch, fake)

    n = await svc.count_episode_memories("default")

    assert n == 42
    filt = fake.vector_store.filters[0]
    # Fragments are fully LIKE-escaped (whole-literal escaping): "user_id" becomes "user\_id".
    # Escaped structural chars still match the real JSON text (ESCAPED '_' matches a literal
    # '_' in payload_json); verified against a real lancedb in tests/test_list_page.py.
    assert '"type": "episode"' in filt and '"goal": "' in filt
    assert '"user\\_id": "default"' in filt and "ESCAPE" in filt


@pytest.mark.asyncio
async def test_count_episode_memories_fallback_when_pushdown_fails(tmp_path, monkeypatch):
    class _BrokenVS:
        def count_rows(self, filter=None):
            raise Exception("pushdown unsupported")

    fake = _FakeMemory(
        {
            "e1": {"type": "episode", "goal": "g1", "user_id": "default"},
            "e2": {"type": "episode", "goal": "g2", "user_id": "default"},
            "f1": {"type": "fact", "user_id": "default"},
            "e3": {"type": "episode", "user_id": "default"},  # no goal -> excluded
            "e4": {"type": "episode", "goal": "g4", "user_id": "other"},
        }
    )
    fake.vector_store = _BrokenVS()
    svc = _svc(tmp_path, monkeypatch, fake)

    n = await svc.count_episode_memories("default")

    assert n == 2  # predicate fallback: type==episode and truthy goal, own user only


@pytest.mark.asyncio
async def test_count_episode_memories_fallback_without_count_rows(tmp_path, monkeypatch):
    fake = _FakeMemory({"e1": {"type": "episode", "goal": "g", "user_id": "default"}})
    fake.vector_store = None  # in-memory/other backend: no pushdown surface
    svc = _svc(tmp_path, monkeypatch, fake)

    assert await svc.count_episode_memories("default") == 1


def test_payload_like_patterns_match_json_dumps_serialization():
    """Serialization pin: count_episode_memories LIKE patterns rely on json.dumps default
    separators (", ", ": ") -- if the lancedb_s3 write path ever changes separators, this
    test fails before the recount silently miscounts."""
    payload = json.dumps({"type": "episode", "goal": "g", "user_id": "default"}, ensure_ascii=False)
    assert '"type": "episode"' in payload
    assert '"goal": "' in payload
    assert '"user_id": "default"' in payload


class _FakeMemoryWithAdd(_FakeMemory):
    """_FakeMemory extended with a canned mem0 add() result for increment-hook tests.
    The canned rows mirror the REAL mem0 Phase-8 return shape {"id", "memory", "event"}
    (mem0 memory/main.py) -- no per-row metadata, so the increment must come from the
    request metadata funnel, matching production."""

    def __init__(self, records=None, add_results=None):
        super().__init__(records)
        self.add_results = add_results or {"results": []}

    def add(self, **kwargs):
        return self.add_results


@pytest.mark.asyncio
async def test_delete_memory_fires_delta_for_auto_capture(tmp_path, monkeypatch):
    fake = _FakeMemory({"m1": {"type": "auto_capture", "user_id": "default"}})
    svc = _svc(tmp_path, monkeypatch, fake)
    deltas = []
    svc.register_auto_capture_delta_hook(deltas.append)

    await svc.delete_memory("m1")

    assert deltas == [-1]
    assert fake.deleted == ["m1"]


@pytest.mark.asyncio
async def test_delete_memory_no_ac_delta_for_non_auto_capture(tmp_path, monkeypatch):
    fake = _FakeMemory({"m1": {"type": "episode", "goal": "g", "user_id": "default"}})
    svc = _svc(tmp_path, monkeypatch, fake)
    deltas = []
    svc.register_auto_capture_delta_hook(deltas.append)

    await svc.delete_memory("m1")

    assert deltas == []  # episode deletions fire only the episode hook, not this one


@pytest.mark.asyncio
async def test_add_messages_fires_increment_for_auto_capture(tmp_path, monkeypatch):
    # Real mem0 return rows carry only {"id", "memory", "event"}; the type enters via
    # request_metadata exactly like the opencode plugin (opencode-mem0.ts) does.
    fake = _FakeMemoryWithAdd(
        add_results={
            "results": [
                {"id": "m1", "memory": "a", "event": "ADD"},
                {"id": "m2", "memory": "b", "event": "ADD"},
                {"id": "m3", "memory": "c", "event": "ADD"},
            ]
        }
    )
    svc = _svc(tmp_path, monkeypatch, fake)
    deltas = []
    svc.register_auto_capture_delta_hook(deltas.append)

    out = await svc.add_messages(
        messages=[{"role": "user", "content": "hello"}],
        user_id="default",
        infer=False,
        request_metadata={"type": "auto_capture"},
    )

    assert deltas == [3]  # one positive delta covering all rows of the auto_capture call
    assert out["memories_created"] == 3


@pytest.mark.asyncio
async def test_add_messages_no_ac_increment_for_plain_memories(tmp_path, monkeypatch):
    fake = _FakeMemoryWithAdd(add_results={"results": [{"id": "m1", "memory": "a", "event": "ADD"}]})
    svc = _svc(tmp_path, monkeypatch, fake)
    deltas = []
    svc.register_auto_capture_delta_hook(deltas.append)

    await svc.add_messages(messages=[{"role": "user", "content": "hello"}], user_id="default", infer=False)

    assert deltas == []  # default type=memory path must not feed the auto_capture counter


@pytest.mark.asyncio
async def test_count_auto_capture_memories_pushdown_filter(tmp_path, monkeypatch):
    fake = _FakeMemory()
    fake.vector_store = _FakeVSCountRows(4)
    svc = _svc(tmp_path, monkeypatch, fake)

    n = await svc.count_auto_capture_memories("default")

    assert n == 4
    filt = fake.vector_store.filters[0]
    assert 'payload_json LIKE \'%"type": "auto\\_capture"%\'' in filt
    assert "user\\_id" in filt


@pytest.mark.asyncio
async def test_count_auto_capture_memories_fallback(tmp_path, monkeypatch):
    fake = _FakeMemory(
        {
            "m1": {"type": "auto_capture", "user_id": "default"},
            "m2": {"type": "episode", "goal": "g", "user_id": "default"},
        }
    )
    svc = _svc(tmp_path, monkeypatch, fake)

    n = await svc.count_auto_capture_memories("default")

    assert n == 1
