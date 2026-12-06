"""Multi-device concurrent consolidation regression cases (p6): global dimension conflict handling

Scenario: multiple devices each running an AgentStore, sharing the same bucket (same storage namespace).
Coverage:
1. Two instances concurrently consolidate the same session → exactly one processes (lock exclusion), episodes not double-written
2. Lock held → skip session, pick next one (batch doesn't dead-wait)
3. Expired lock from crashed device can be taken over (TTL steal + read-back verification)
4. State merge write no lost updates (both instances' records preserved)
"""

import asyncio
import json
import os
import time

import pytest

pytestmark = pytest.mark.integration

from agentstore.consolidation_service import ConsolidationService
from agentstore.llm_client import AgentStoreConfig
from agentstore.storage.factory import get_file_storage

CONFIG = os.path.join(os.path.dirname(__file__), "test_config.yaml")

GOOD_LLM = '[{"goal": "修复 401", "outcome": "成功：移走遗留配置", "lesson": "先查目录树"}]'


class FakeMemory:
    def __init__(self):
        self.adds = []

    def add(self, **kwargs):
        self.adds.append(kwargs)
        return {"results": [{"id": f"m{len(self.adds)}-{id(self)}"}]}


class FakeService:
    def __init__(self, storage):
        self._storage = storage
        self._memory = FakeMemory()
        self._canonical_user_id = "default"
        self._episodes_store: dict = {}

    async def get_session_episodes(self, user_id, session_id):
        return list(self._episodes_store.get(session_id, []))

    async def delete_memory(self, memory_id):
        for sid, eps in self._episodes_store.items():
            self._episodes_store[sid] = [e for e in eps if e["id"] != memory_id]

    async def get_all_memories(self, user_id):
        from agentstore.models import SearchResult

        return SearchResult(results=[], total=0)

    async def search_memory(self, query, user_id, top_k=10, filters=None, search_mode=None, bm25_k=1.5):
        from agentstore.models import SearchResult

        return SearchResult(results=[], total=0)


def _make_service(tmp_path, device_id):
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    svc = ConsolidationService(AgentStoreConfig(CONFIG), FakeService(storage), device_id=device_id)
    svc._delay = 0
    return svc, storage


async def _seed(storage, sid, updated=1_700_000_000_000):
    export = {
        "info": {"id": sid, "directory": "/work/proj", "time": {"updated": updated}},
        "messages": [{"info": {"role": "user"}, "parts": [{"type": "text", "text": "修 401"}]}],
    }
    await storage.store(f"sessions/default/{sid}/export.json", json.dumps(export, ensure_ascii=False), overwrite=True)
    try:
        async with storage.open("sync/cursor.json") as f:
            cursor = json.loads(f.read().decode())
    except FileNotFoundError:
        cursor = {}
    cursor[sid] = {"updated": updated, "messages": 1, "synced_at": 1.0}
    await storage.store("sync/cursor.json", json.dumps(cursor), overwrite=True)


class TestConcurrentSameSession:
    @pytest.mark.asyncio
    async def test_two_devices_one_session_exactly_once(self, tmp_path, monkeypatch):
        """Two devices concurrently consolidate same session: lock exclusion → exactly one processes, no duplicate episodes"""
        svc_a, storage = _make_service(tmp_path, "device-A")
        svc_b, _ = _make_service(tmp_path, "device-B")
        await _seed(storage, "ses_race")
        monkeypatch.setattr(ConsolidationService, "_call_llm", lambda self, prompt: GOOD_LLM)
        # widen lock contention window by slowing LLM extraction (not needed but realistic)
        orig = ConsolidationService._consolidate_one

        async def slow_one(self, sid, updated, state):
            await asyncio.sleep(0.05)
            return await orig(self, sid, updated, state)

        monkeypatch.setattr(ConsolidationService, "_consolidate_one", slow_one)

        ra, rb = await asyncio.gather(
            svc_a.consolidate_batch(force=True),
            svc_b.consolidate_batch(force=True),
        )
        processed = (1 if ra.get("ran") else 0) + (1 if rb.get("ran") else 0)
        assert processed == 1, f"both devices processed same session: {ra}, {rb}"
        total_adds = len(svc_a._service._memory.adds) + len(svc_b._service._memory.adds)
        assert total_adds == 1, f"episodes double-written: {total_adds}"
        # lock released
        assert not os.path.exists(tmp_path / "consolidation" / "locks" / "ses_race.json")


class TestLockContentionSkipsToNext:
    @pytest.mark.asyncio
    async def test_locked_session_skipped_next_processed(self, tmp_path, monkeypatch):
        """ses_1 locked by another device → this device's batch skips it, processes ses_2"""
        svc_a, storage = _make_service(tmp_path, "device-A")
        svc_b, _ = _make_service(tmp_path, "device-B")
        await _seed(storage, "ses_1")
        await _seed(storage, "ses_2")
        # A pre-acquired ses_1 lock
        assert await svc_a._try_lock("ses_1") is True
        monkeypatch.setattr(ConsolidationService, "_call_llm", lambda self, prompt: GOOD_LLM)

        result = await svc_b.consolidate_batch(force=True)
        assert result["locked_skipped"] == 1
        processed_sids = [r["session_id"] for r in result["results"]]
        assert "ses_1" not in processed_sids
        assert "ses_2" in processed_sids
        await svc_a._unlock("ses_1")


class TestExpiredLockSteal:
    @pytest.mark.asyncio
    async def test_expired_lock_taken_over(self, tmp_path, monkeypatch):
        """Expired lock from crashed device: new device takes over and completes normally"""
        svc_b, storage = _make_service(tmp_path, "device-B")
        await _seed(storage, "ses_dead")
        # forge dead device's expired lock
        await storage.store(
            "consolidation/locks/ses_dead.json",
            json.dumps({"owner": "dead-device", "acquired_at": time.time() - 1000, "expires_at": time.time() - 400}),
            overwrite=True,
        )
        monkeypatch.setattr(ConsolidationService, "_call_llm", lambda self, prompt: GOOD_LLM)
        result = await svc_b.consolidate_batch(force=True)
        assert result["ran"] is True and result["episodes"] == 1
        assert result.get("locked_skipped", 0) == 0

    @pytest.mark.asyncio
    async def test_live_lock_blocks(self, tmp_path):
        """Active lock from other device (not expired): cannot acquire"""
        svc_a, storage = _make_service(tmp_path, "device-A")
        svc_b, _ = _make_service(tmp_path, "device-B")
        await _seed(storage, "ses_live")
        assert await svc_a._try_lock("ses_live") is True
        assert await svc_b._try_lock("ses_live") is False
        # A releases, B can acquire
        await svc_a._unlock("ses_live")
        assert await svc_b._try_lock("ses_live") is True


class TestStateMergeWrite:
    @pytest.mark.asyncio
    async def test_concurrent_state_saves_no_lost_update(self, tmp_path, monkeypatch):
        """Two devices concurrently save state: both session records present (CAS merge write)"""
        svc_a, storage = _make_service(tmp_path, "device-A")
        svc_b, _ = _make_service(tmp_path, "device-B")
        await _seed(storage, "ses_a")
        await _seed(storage, "ses_b")
        monkeypatch.setattr(ConsolidationService, "_call_llm", lambda self, prompt: GOOD_LLM)

        await asyncio.gather(
            svc_a.consolidate_batch(force=True),
            svc_b.consolidate_batch(force=True),
        )
        state = await svc_a._load_state()
        # both device session records must exist (no lost update); which device owns is irrelevant
        sids = set(state.get("sessions", {}).keys())
        assert {"ses_a", "ses_b"} <= sids, f"lost update: {sids}"
        assert all(r["status"] == "done" for r in state["sessions"].values())


class TestSupersedeMerge:
    @pytest.mark.asyncio
    async def test_supersede_survives_cas_merge(self, tmp_path):
        """F6 #15 regression: superseded status marker survives CAS union merge and is visible remotely (del key would resurrect)"""
        svc_a, storage = _make_service(tmp_path, "device-A")
        svc_b, _ = _make_service(tmp_path, "device-B")
        # remote (B perspective) pre-seeded: donor fingerprint as active rule
        seed_state = {
            "sessions": {},
            "rules": {
                "oldfp": {
                    "rule_id": "rule-old",
                    "text": "t",
                    "polarity": "positive",
                    "topic": "x",
                    "refs": ["e1", "e2"],
                    "member_ids": ["e1", "e2"],
                    "created_at": 1,
                }
            },
        }
        await storage.store("consolidation/state.json", json.dumps(seed_state), overwrite=True)
        # A writes replacement: oldfp marked superseded + new fp written, via _save_state merge
        state = await svc_a._load_state()
        state["rules"]["oldfp"]["status"] = "superseded"
        state["rules"]["oldfp"]["superseded_by"] = "newfp"
        state["rules"]["newfp"] = {
            "rule_id": "rule-new",
            "text": "t",
            "polarity": "positive",
            "topic": "x",
            "refs": ["e1", "e2", "e3"],
            "member_ids": ["e1", "e2", "e3"],
            "created_at": 2,
        }
        state["last_run"] = time.time()
        svc_a._touched_rules.update({"oldfp", "newfp"})
        await svc_a._save_state(state)
        # B reloads: superseded marker must survive (before fix, del key would be resurrected by union merge)
        merged = await svc_b._load_state()
        await svc_b._ensure_rules_loaded(merged)  # lazy union moved out of _load_state (etag-cached)
        assert merged["rules"]["oldfp"]["status"] == "superseded"
        assert merged["rules"]["oldfp"]["superseded_by"] == "newfp"
        assert merged["rules"]["newfp"]["rule_id"] == "rule-new"
