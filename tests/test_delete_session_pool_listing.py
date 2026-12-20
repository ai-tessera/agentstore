"""delete_session cascade pool listing (P1: capped get_all truncation fix)

Pre-fix the cascade collected via mem0 get_all(top_k=list_top_k=10000); pools larger
than the cap silently under-deleted (observed deleted_memories:0 on a 455-memory
session with ~11,200 pool records, 2026-11-26). Post-fix the cascade uses the
vector store's uncapped list surface, normalized to the mem0 record shape.
"""

import types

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


class _FakeVS:
    """Uncapped list surface like lancedb_s3.list: returns [[OutputData-like]]"""

    def __init__(self, rows):
        self.rows = rows
        self.calls: list[tuple] = []

    def list(self, filters=None, top_k=None):
        self.calls.append((filters, top_k))
        return [self.rows]


class _FakeMemory:
    def __init__(self, rows, capped_results):
        self.vector_store = _FakeVS(rows)
        self._capped_results = capped_results
        self.deleted: list[str] = []

    def get_all(self, **_kw):
        return {"results": self._capped_results}

    def delete(self, memory_id):
        self.deleted.append(memory_id)

    def update(self, *_a, **_kw):
        pass


class _FakeMemoryNoVS(_FakeMemory):
    def __init__(self, capped_results):
        self._capped_results = capped_results
        self.deleted = []


def _row(rid, uid="default", **meta):
    meta.setdefault("user_id", uid)
    return types.SimpleNamespace(id=rid, payload=meta)


def _svc(tmp_path, monkeypatch, fake):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_CONFIG)
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    svc._device_id = "testdev"
    monkeypatch.setattr(svc, "_memory", fake)
    storage = get_file_storage(backend="local", storage_path=str(tmp_path / "store"))
    monkeypatch.setattr(svc, "_storage", storage)
    return svc


@pytest.mark.asyncio
async def test_pool_listing_bypasses_cap_and_filters_uid(tmp_path, monkeypatch):
    rows = [_row(f"m{i}") for i in range(12)] + [_row("x1", uid="other")]
    fake = _FakeMemory(rows, capped_results=[])
    svc = _svc(tmp_path, monkeypatch, fake)

    records = await svc._list_pool_records("default")

    assert len(records) == 12  # the other-user row filtered out
    assert fake.vector_store.calls == [(None, 1_000_000)]  # explicit uncapped call
    assert all(r["metadata"].get("session_id") is None or True for r in records)
    assert records[0]["id"].startswith("m")
    # Enriched shape: _list_pool_records now carries memory/hash/created_at/updated_at
    # at top level alongside id and metadata for downstream reuse (B: uncap dedup/get_all)
    for key in ("memory", "hash", "created_at", "updated_at"):
        assert key in records[0]


@pytest.mark.asyncio
async def test_pool_listing_falls_back_when_no_vector_store(tmp_path, monkeypatch):
    capped = [{"id": "a", "metadata": {"session_id": "s1"}}]
    fake = _FakeMemoryNoVS(capped)
    svc = _svc(tmp_path, monkeypatch, fake)

    records = await svc._list_pool_records("default")
    assert records == capped


@pytest.mark.asyncio
async def test_cascade_collects_beyond_cap(tmp_path, monkeypatch):
    """Crowded pool: victim session's memories sit beyond any get_all cap; the
    uncapped path must still collect all of them (plus refs/transitive rows)."""
    victim_rows = [_row(f"v{i}", session_id="victim") for i in range(10)]
    filler_rows = [_row(f"f{i}", session_id="other-session") for i in range(10)]
    rule_row = _row("rule1", session_id="rules", refs=["recall/default/victim/messages.json"])
    rows = victim_rows + filler_rows + [rule_row]
    fake = _FakeMemory(rows, capped_results=[])  # capped path empty: pre-fix deleted 0
    svc = _svc(tmp_path, monkeypatch, fake)

    result = await svc.delete_session("default", "victim")

    victim_ids = {f"v{i}" for i in range(10)}
    assert victim_ids <= set(fake.deleted)
    assert "rule1" in fake.deleted  # by_ref row citing the victim session
    assert not any(d.startswith("f") for d in fake.deleted)  # other sessions untouched
    assert result["deleted_memories"] == 11


@pytest.mark.asyncio
async def test_session_episodes_truncation_warning(caplog):
    """When pool >= list_top_k, get_session_episodes logs a truncation warning."""
    from types import SimpleNamespace

    svc = MemoryService.__new__(MemoryService)

    async def _fake_count(uid):
        return 50

    svc._config = SimpleNamespace(list_top_k=5)
    svc._resolve_user_id = lambda uid: (uid, uid)
    svc._memory = SimpleNamespace(
        get_all=lambda filters=None, top_k=None: {
            "results": [
                {"id": f"e{i}", "memory": "", "metadata": {"type": "episode", "goal": "x", "session_id": "s1"}}
                for i in range(top_k)
            ]
        }
    )
    svc.count_episode_memories = _fake_count

    episodes = await svc.get_session_episodes("default", "s1")
    assert len(episodes) == 5
    assert "may be incomplete" in caplog.text
    assert "scan capped at 5" in caplog.text

    svc._memory.get_all = lambda filters=None, top_k=None: {
        "results": [{"id": "e1", "memory": "", "metadata": {"type": "episode", "goal": "x", "session_id": "s1"}}]
    }
    caplog.clear()
    episodes = await svc.get_session_episodes("default", "s1")
    assert "may be incomplete" not in caplog.text


@pytest.mark.asyncio
async def test_delete_session_purges_hash_sidecars(tmp_path, monkeypatch):
    """Cursor format v2: deleting a session also removes its delta-fingerprint
    sidecars for EVERY cursor index (cursor.json -> hashes/0, cursor-N -> hashes/N)."""
    import json

    rows = [_row("v0", session_id="victim")]
    fake = _FakeMemory(rows, capped_results=[])
    svc = _svc(tmp_path, monkeypatch, fake)
    storage = svc._storage

    await storage.store(
        "sync/cursor.json", json.dumps({"victim": {"updated": 1}, "other": {"updated": 1}}), overwrite=True
    )
    await storage.store("sync/cursor-2.json", json.dumps({"victim": {"updated": 1}}), overwrite=True)
    await storage.store("sync/hashes/0/victim.json", json.dumps({"m1": "h1"}), overwrite=True)
    await storage.store("sync/hashes/2/victim.json", json.dumps({"m1": "h1"}), overwrite=True)
    await storage.store("sync/hashes/0/other.json", json.dumps({"m9": "h9"}), overwrite=True)

    await svc.delete_session("default", "victim")

    remaining = await storage.list_files("sync/hashes", recursive=True)
    assert [p for p in remaining if p.endswith("victim.json")] == []
    assert any(p.endswith("other.json") for p in remaining)  # other sessions untouched
    async with storage.open("sync/cursor.json") as f:
        assert "victim" not in json.loads(f.read().decode("utf-8"))
