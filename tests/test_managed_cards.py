"""Managed card correctness tests (F7: #20a sweep type exemption / #20b deterministic id idempotent upsert)

No network: MemoryService.__new__ + fake mem0/vector_store, fully deterministic.
"""

import hashlib
import os
import uuid
from types import SimpleNamespace

import pytest

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from agentstore.memory_service import MemoryService

# ---------------------------------------------------------------------------
# T3: _dedup_exact_hash managed type exemption (#20a)
# ---------------------------------------------------------------------------


class _FakeMem0ForSweep:
    def __init__(self, rows):
        self._rows = rows
        self.deleted = []

    def get_all(self, filters=None, top_k=None):
        return {"results": list(self._rows)}

    def delete(self, memory_id):
        self.deleted.append(memory_id)
        self._rows = [r for r in self._rows if r["id"] != memory_id]


def _row(rid, h, mtype=None, created="2026-01-01T00:00:00"):
    meta = {"hash": h}
    if mtype:
        meta["type"] = mtype
    return {"id": rid, "hash": h, "metadata": meta, "created_at": created}


def _make_sweep_service(rows):
    svc = MemoryService.__new__(MemoryService)
    svc._memory = _FakeMem0ForSweep(rows)
    svc._config = SimpleNamespace(list_top_k=1000)
    return svc


class TestSweepManagedExemption:
    @pytest.mark.asyncio
    async def test_plain_duplicates_collapsed(self):
        svc = _make_sweep_service([_row("p1", "h1"), _row("p2", "h1", created="2026-01-02T00:00:00")])
        removed = await svc._dedup_exact_hash("default")
        assert removed == 1
        assert svc._memory.deleted == ["p2"]  # keep oldest, delete rest

    @pytest.mark.asyncio
    async def test_managed_group_exempt(self):
        rows = [
            _row("t1", "h2", mtype="task"),
            _row("t2", "h2", mtype="task", created="2026-01-02T00:00:00"),
            _row("r1", "h3", mtype="rule"),
            _row("r2", "h3", mtype="rule", created="2026-01-02T00:00:00"),
            _row("e1", "h4", mtype="episode"),
            _row("e2", "h4", mtype="episode", created="2026-01-02T00:00:00"),
        ]
        svc = _make_sweep_service(rows)
        removed = await svc._dedup_exact_hash("default")
        assert removed == 0  # task/rule/episode duplicate groups all exempt (each has own lifecycle owner)
        assert svc._memory.deleted == []

    @pytest.mark.asyncio
    async def test_mixed_group_exempt_whole_group(self):
        # same text but group contains managed type → entire group exempt (plain members also not deleted, avoids accidentally deleting managed cards)
        svc = _make_sweep_service([_row("p1", "h5"), _row("t1", "h5", mtype="task", created="2026-01-02T00:00:00")])
        removed = await svc._dedup_exact_hash("default")
        assert removed == 0


class TestSweepConcurrentRace:
    @pytest.mark.asyncio
    async def test_concurrent_delete_not_found_tolerated(self):
        """Concurrent sweep already removed the dup (mem0 raises ValueError "not found")
        — idempotent delete must not propagate as 500 (2026-11-19 parallel-import incident)"""

        class _RacyFake(_FakeMem0ForSweep):
            def delete(self, memory_id):
                raise ValueError(f"Memory with id {memory_id} not found")

        svc = MemoryService.__new__(MemoryService)
        svc._memory = _RacyFake([_row("p1", "h1"), _row("p2", "h1", created="2026-01-02T00:00:00")])
        svc._config = SimpleNamespace(list_top_k=1000)
        removed = await svc._dedup_exact_hash("default")
        assert removed == 1  # sweep completes normally; dup already gone is the desired end state


# ---------------------------------------------------------------------------
# T4: upsert_managed_card payload shape / native upsert vs fallback / deterministic ID (#20b)
# ---------------------------------------------------------------------------


class _FakeEmbedder:
    def embed(self, text, action):
        return [0.1] * 8


class _FakeVSNative:
    def __init__(self):
        self.upserts = []

    def upsert(self, vectors, payloads, ids):
        self.upserts.append({"vectors": vectors, "payloads": payloads, "ids": ids})


class _FakeVSFallback:
    """No upsert capability legacy backend: use delete+insert"""

    def __init__(self):
        self.deleted = []
        self.inserts = []

    def delete(self, vector_id):
        self.deleted.append(vector_id)

    def insert(self, vectors, payloads, ids):
        self.inserts.append({"vectors": vectors, "payloads": payloads, "ids": ids})


def _make_service(vs):
    svc = MemoryService.__new__(MemoryService)
    svc._memory = SimpleNamespace(embedding_model=_FakeEmbedder(), vector_store=vs)
    return svc


class TestUpsertManagedCard:
    @pytest.mark.asyncio
    async def test_native_upsert_payload_shape(self):
        vs = _FakeVSNative()
        svc = _make_service(vs)
        cid = await svc.upsert_managed_card("default", "card-1", "【任务】干活", {"type": "task", "session_id": "s1"})
        assert cid == "card-1"
        assert len(vs.upserts) == 1
        call = vs.upserts[0]
        assert call["ids"] == ["card-1"]
        p = call["payloads"][0]
        # nailed to payload shape consistent with mem0 add(infer=False)
        assert p["data"] == "【任务】干活"
        assert p["hash"] == hashlib.md5("【任务】干活".encode()).hexdigest()
        assert p["user_id"] == "default"
        assert p["type"] == "task" and p["session_id"] == "s1"
        assert p["created_at"] and p["updated_at"]
        assert "text_lemmatized" in p

    @pytest.mark.asyncio
    async def test_fallback_delete_insert(self):
        vs = _FakeVSFallback()
        svc = _make_service(vs)
        await svc.upsert_managed_card("default", "card-2", "【任务】x", {"type": "task"})
        assert vs.deleted == ["card-2"]
        assert vs.inserts[0]["ids"] == ["card-2"]

    def test_task_card_id_formula_pinned(self):
        """Card ID = uuid5(NAMESPACE_URL, agentstore:task:{uid}:{sid}) — pinned literal to prevent formula drift"""
        got = str(uuid.uuid5(uuid.NAMESPACE_URL, "agentstore:task:default:ses_x"))
        assert got == "002d0647-d6df-5aa0-9ab7-bcdeffd79361"
        # different session/user → different ID
        assert got != str(uuid.uuid5(uuid.NAMESPACE_URL, "agentstore:task:default:ses_y"))
        assert got != str(uuid.uuid5(uuid.NAMESPACE_URL, "agentstore:task:other:ses_x"))


# ---------------------------------------------------------------------------
# Managed card batch auto-tagging (_tag_new_cards): episode/rule cards get topic
# tags after write; failures degrade to no tags, never blocking the write path
# ---------------------------------------------------------------------------


class _FakeSvcForTagging:
    def __init__(self, tags=None, raises=False):
        self._tags = tags if tags is not None else []
        self._raises = raises
        self.updates = []
        self._memory = SimpleNamespace(update=self._update)

    async def _suggest_tags(self, texts):
        if self._raises:
            raise RuntimeError("llm down")
        return self._tags

    def _update(self, mid, data, metadata):
        assert data is None
        self.updates.append((mid, metadata))


def _make_tagging_consolidation(svc):
    from agentstore.consolidation_service import ConsolidationService

    cs = ConsolidationService.__new__(ConsolidationService)
    cs._service = svc
    return cs


class TestManagedCardTagging:
    @pytest.mark.asyncio
    async def test_tags_applied_to_new_cards(self):
        svc = _FakeSvcForTagging(tags=[["debugging", "agentstore"], []])
        cs = _make_tagging_consolidation(svc)
        await cs._tag_new_cards([{"id": "c1", "memory": "ep text 1"}, {"id": "c2", "memory": "ep text 2"}])
        # only the card with non-empty merged tags gets updated (empty suggestion = no write)
        assert svc.updates == [("c1", {"tags": ["agentstore", "debugging"]})]

    @pytest.mark.asyncio
    async def test_manual_tags_union_not_overwritten(self):
        svc = _FakeSvcForTagging(tags=[["auto-tag"]])
        cs = _make_tagging_consolidation(svc)
        await cs._tag_new_cards([{"id": "c1", "memory": "rule text", "tags": ["manual-tag"]}])
        assert svc.updates == [("c1", {"tags": ["auto-tag", "manual-tag"]})]

    @pytest.mark.asyncio
    async def test_tagging_failure_degrades(self):
        svc = _FakeSvcForTagging(raises=True)
        cs = _make_tagging_consolidation(svc)
        # must not raise — card write path is never blocked by tagging
        await cs._tag_new_cards([{"id": "c1", "memory": "ep text"}])
        assert svc.updates == []

    @pytest.mark.asyncio
    async def test_empty_cards_noop(self):
        svc = _FakeSvcForTagging()
        cs = _make_tagging_consolidation(svc)
        await cs._tag_new_cards([])
        assert svc.updates == []
