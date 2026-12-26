"""Rules-v2 lazy load + per-shard etag cache (2c): _load_state must not read rule bodies
on idle rounds; _ensure_rules_loaded migrates once, then HEADs 64 tiny shards and GETs
only shards whose etag changed.

Storage spy counts body reads to prove the byte-level win; union/save semantics are
covered by tests/test_rules_state_split.py.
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
    """Wraps LocalFileStorage; counts rules-v1 and v2-shard body reads."""

    def __init__(self, inner):
        self._inner = inner
        self.body_reads = 0  # v1 consolidation/rules-state.json
        self.shard_reads = 0  # consolidation/rules-v2/shards/*.json

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def read_with_etag(self, file_path: str):
        content, etag = await self._inner.read_with_etag(file_path)
        if file_path == "consolidation/rules-state.json":
            self.body_reads += 1
        elif file_path.startswith("consolidation/rules-v2/shards/"):
            self.shard_reads += 1
        return content, etag


def _svc(tmp_path):
    inner = get_file_storage(backend="local", storage_path=str(tmp_path))
    storage = SpyStorage(inner)
    svc = ConsolidationService(AgentStoreConfig(CONFIG), FakeService(storage))
    return svc, storage


SPLIT = {
    "rules": {
        "00fp1": {"rule_id": "rule-1", "member_ids": ["a0"], "polarity": "warning", "created_at": 1},
        "01fp2": {"rule_id": "rule-2", "member_ids": ["b0"], "polarity": "positive", "created_at": 2},
    }
}


@pytest.mark.asyncio
async def test_load_state_does_not_read_rules_body(tmp_path):
    """Idle-round load: main file only, zero rules-state/shard body reads."""
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}, "totals": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()

    assert storage.body_reads == 0 and storage.shard_reads == 0
    assert state.get("rules") in ({}, None)  # split not unioned yet


@pytest.mark.asyncio
async def test_ensure_migrates_once_then_head_only(tmp_path):
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    assert storage.body_reads == 1  # v1 migration read once
    assert set(state["rules"]) == {"00fp1", "01fp2"}

    # Second ensure: HEAD probes only, no shard body reads
    state2 = await svc._load_state()
    await svc._ensure_rules_loaded(state2)
    assert storage.body_reads == 1 and storage.shard_reads == 0
    assert set(state2["rules"]) == {"00fp1", "01fp2"}


@pytest.mark.asyncio
async def test_etag_change_forces_refetch(tmp_path):
    """A remote writer rotates one shard etag -> only that cached shard must be re-GET."""
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    assert storage.shard_reads == 0

    shard_path = svc._rule_shard_path(0)
    body = json.loads((tmp_path / shard_path).read_text())
    body["rules"]["00fp3"] = {"rule_id": "rule-3", "member_ids": [], "created_at": 3}
    await storage.store(shard_path, json.dumps(body, separators=(",", ":")), overwrite=True)
    # Local pseudo-etag = mtime_ns; consecutive writes can collide within fs timestamp
    # granularity under suite load -- pin an explicit distinct mtime (production S3
    # rotates a real ETag on every write, immune to this).
    p = tmp_path / shard_path
    os.utime(p, ns=(p.stat().st_atime_ns, p.stat().st_mtime_ns + 10_000_000))

    state2 = await svc._load_state()
    await svc._ensure_rules_loaded(state2)
    assert storage.shard_reads == 1  # only the changed shard
    assert {"00fp1", "00fp3", "01fp2"} <= set(state2["rules"])


@pytest.mark.asyncio
async def test_save_refreshes_cache_without_refetch(tmp_path):
    """Successful shard CAS updates cache/etag from the write result; the next ensure is
    HEAD-only again."""
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    svc._touched_rules.add("00fp1")
    state["rules"]["00fp1"] = {"rule_id": "rule-1", "member_ids": ["a0"], "created_at": 10}
    assert await svc._save_rules_split(state) is True
    reads_after_save = storage.shard_reads

    state2 = await svc._load_state()
    await svc._ensure_rules_loaded(state2)
    assert storage.shard_reads == reads_after_save  # cache warm from write result
    assert set(state2["rules"]) == {"00fp1", "01fp2"}


@pytest.mark.asyncio
async def test_cas_failure_invalidates_cache(tmp_path):
    """3 collisions -> full cache invalidated so unsaved mutations are never served."""
    svc, storage = _svc(tmp_path)
    await storage.store("consolidation/state.json", json.dumps({"sessions": {}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps(SPLIT), overwrite=True)

    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    svc._touched_rules.add("00fp1")
    state["rules"]["00fp1"] = dict(SPLIT["rules"]["00fp1"])

    orig_put = storage._inner.put_if_match

    async def conflict(file_path, data, etag):
        if file_path.startswith("consolidation/rules-v2/shards/"):
            return False, ""
        return await orig_put(file_path, data, etag)

    storage._inner.put_if_match = conflict
    try:
        assert await svc._save_rules_split(state) is False
        assert svc._rules_cache is None
    finally:
        storage._inner.put_if_match = orig_put
