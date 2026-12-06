"""Rules-state lazy load + etag cache (2026-12-05): _load_state must not read the
~20MB consolidation/rules-state.json body on idle rounds; consumers go through
_ensure_rules_loaded, which re-reads the body only when the remote etag changes.

Storage spy counts per-key body reads to prove the byte-level win; union/save
semantics are covered by tests/test_rules_state_split.py.
"""

import json
import os

import pytest

pytestmark = pytest.mark.integration

from agentstore.consolidation_service import ConsolidationService
from agentstore.llm_client import AgentStoreConfig
from agentstore.storage.factory import get_file_storage

CONFIG = os.path.join(os.path.dirname(__file__), "test_config.yaml")


class FakeService:
    def __init__(self, storage):
        self._storage = storage
        self._canonical_user_id = "default"
        self._memory = type("FakeMem0", (), {"get": lambda _s, _rid: None})()


class SpyStorage:
    """Wraps LocalFileStorage; counts body reads of rules-state.json."""

    def __init__(self, inner):
        self._inner = inner
        self.body_reads = 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def read_with_etag(self, file_path: str):
        content, etag = await self._inner.read_with_etag(file_path)
        if file_path == "consolidation/rules-state.json":
            self.body_reads += 1
        return content, etag


def _svc(tmp_path):
    inner = get_file_storage(backend="local", storage_path=str(tmp_path))
    storage = SpyStorage(inner)
    svc = ConsolidationService(AgentStoreConfig(CONFIG), FakeService(storage))
    return svc, storage


SPLIT = {
    "rules": {
        "fp1": {"rule_id": "rule-1", "member_ids": ["a0"], "polarity": "warning", "created_at": 1},
        "fp2": {"rule_id": "rule-2", "member_ids": ["b0"], "polarity": "positive", "created_at": 2},
    }
}


@pytest.mark.asyncio
async def test_load_state_does_not_read_rules_body(tmp_path):
    """Idle-round load: main file only, zero rules-state body reads."""
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}, "totals": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()

    assert storage.body_reads == 0
    assert state.get("rules") in ({}, None)  # split not unioned yet


@pytest.mark.asyncio
async def test_ensure_loads_once_then_etag_cached(tmp_path):
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    assert storage.body_reads == 1
    assert set(state["rules"]) == {"fp1", "fp2"}

    # Second ensure (e.g. next round's status call): HEAD probe only, no body read
    state2 = await svc._load_state()
    await svc._ensure_rules_loaded(state2)
    assert storage.body_reads == 1
    assert set(state2["rules"]) == {"fp1", "fp2"}


@pytest.mark.asyncio
async def test_etag_change_forces_refetch(tmp_path):
    """A remote writer rotates the etag -> cached copy must not be served."""
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    assert storage.body_reads == 1

    remote = {"rules": {"fp3": {"rule_id": "rule-3", "member_ids": [], "created_at": 3}}}
    await storage.store("consolidation/rules-state.json", json.dumps(remote), overwrite=True)
    # Local pseudo-etag = mtime_ns; consecutive writes can collide within fs timestamp
    # granularity under suite load -- pin an explicit distinct mtime (production S3
    # rotates a real ETag on every write, immune to this).
    p = tmp_path / "consolidation" / "rules-state.json"
    os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 10_000_000))

    state2 = await svc._load_state()
    await svc._ensure_rules_loaded(state2)
    assert storage.body_reads == 2
    assert set(state2["rules"]) == {"fp3"}  # fresh remote content, not stale cache


@pytest.mark.asyncio
async def test_save_refreshes_cache_without_refetch(tmp_path):
    """Successful union-CAS updates (cache, etag) from the write result; the next
    ensure is HEAD-only again."""
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()
    svc._touched_rules.add("fp1")
    svc._drained_legacy_rules = {}
    state["rules"] = {"fp1": {"rule_id": "rule-1", "member_ids": ["a0"], "created_at": 1}}
    assert await svc._save_rules_split(state) is True
    reads_after_save = storage.body_reads

    state2 = await svc._load_state()
    await svc._ensure_rules_loaded(state2)
    assert storage.body_reads == reads_after_save  # cache warm from save result
    assert set(state2["rules"]) == {"fp1", "fp2"}


@pytest.mark.asyncio
async def test_cas_failure_invalidates_cache(tmp_path):
    """3 collisions -> cache invalidated so unsaved mutations are never served."""
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()
    svc._touched_rules.add("fp1")
    svc._drained_legacy_rules = {}
    state["rules"] = {"fp1": dict(SPLIT["rules"]["fp1"])}

    orig_put = storage._inner.put_if_match

    async def conflict(file_path, data, etag):
        return False, ""

    storage._inner.put_if_match = conflict
    try:
        assert await svc._save_rules_split(state) is False
        assert svc._rules_cache is None and svc._rules_cache_etag is None
    finally:
        storage._inner.put_if_match = orig_put
