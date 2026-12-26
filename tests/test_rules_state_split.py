"""Rules-state v2 shards (2c): migration, perpetual legacy drain, per-shard union CAS,
and gc. Every assertion reads the FILES BACK from storage (not just the in-memory dict).

Legacy consolidation/rules-state.json (v1) and the main state.json "rules" key remain
migration input only; once rules-v2/manifest.json exists they are never mutated by the
rules path, so deleting the manifest rolls back to the untouched legacy state.
"""

import base64
import json
import os

import pytest

pytestmark = pytest.mark.integration

from agentstore.consolidation_service import RULES_MEMBER_HASH_BYTES, RULES_V2_MANIFEST, ConsolidationService
from agentstore.llm_client import AgentStoreConfig
from agentstore.storage.factory import get_file_storage

CONFIG = os.path.join(os.path.dirname(__file__), "test_config.yaml")


class FakeService:
    def __init__(self, storage, live_ids=()):
        self._storage = storage
        self._canonical_user_id = "default"
        live = set(live_ids)

        def _get(_self, rid):
            return {"id": rid, "memory": "live", "metadata": {}} if rid in live else None

        self._memory = type("FakeMem0", (), {"get": _get})()


def _svc(tmp_path, live_ids=()):
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    svc = ConsolidationService(AgentStoreConfig(CONFIG), FakeService(storage, live_ids))
    return svc, storage


async def _read_json(storage, key):
    async with storage.open(key) as f:
        return json.loads(f.read().decode("utf-8"))


async def _exists(storage, key):
    try:
        await _read_json(storage, key)
        return True
    except FileNotFoundError:
        return False


async def _all_shard_rules(storage):
    rules = {}
    for shard_id in range(64):
        path = f"consolidation/rules-v2/shards/{shard_id:02x}.json"
        if not await _exists(storage, path):
            continue
        body = await _read_json(storage, path)
        assert body["shard"] == shard_id
        assert body["schema"] == 2
        rules.update({fp: ConsolidationService._decode_rule_entry(entry) for fp, entry in body["rules"].items()})
    return rules


def _hash_set(ids):
    import hashlib

    return {hashlib.sha256(str(i).encode()).digest()[:RULES_MEMBER_HASH_BYTES].hex() for i in ids}


LEGACY_RULES = {
    "lfp1": {
        "rule_id": "rule-1",
        "text": "old fat text",
        "polarity": "warning",
        "topic": "auth troubleshooting",
        "refs": ["a0"],
        "member_ids": ["a0", "a1", "a2"],
        "created_at": 1,
        "prompt_version": "p6-s3",
    },
    "lfp2": {"rule_id": "rule-2", "polarity": "positive", "member_ids": ["b0"], "created_at": 2},
}


@pytest.mark.asyncio
async def test_migrate_legacy_to_v2_and_wipe_main(tmp_path):
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/state.json",
        json.dumps({"sessions": {}, "totals": {"runs": 0}, "rules": dict(LEGACY_RULES)}),
        overwrite=True,
    )
    state = await svc._load_state()
    assert set(state["rules"]) == {"lfp1", "lfp2"}  # union sees legacy before drain

    await svc._save_state(state)

    main = await _read_json(storage, "consolidation/state.json")
    assert main["rules"] == {}  # main wiped after successful migration
    assert await _exists(storage, RULES_V2_MANIFEST)
    shards = await _all_shard_rules(storage)
    assert set(shards) == {"lfp1", "lfp2"}
    assert shards["lfp1"]["member_hashes"] == sorted(_hash_set(["a0", "a1", "a2"]))
    assert "text" not in shards["lfp1"] and "member_ids" not in shards["lfp1"]
    assert not await _exists(storage, "consolidation/rules-state.json")


@pytest.mark.asyncio
async def test_v1_split_wins_on_fingerprint_collision(tmp_path):
    svc, storage = _svc(tmp_path)
    fat = {"rule_id": "rule-1", "text": "fat", "polarity": "warning", "member_ids": ["a0"], "created_at": 1}
    slim = {
        "rule_id": "rule-9",
        "member_ids": ["a0", "a1"],
        "prompt_version": "x",
        "polarity": "positive",
        "created_at": 9,
    }
    await storage.store("consolidation/state.json", json.dumps({"rules": {"fp": fat}}), overwrite=True)
    await storage.store("consolidation/rules-state.json", json.dumps({"rules": {"fp": slim}}), overwrite=True)
    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    assert state["rules"]["fp"]["rule_id"] == "rule-9"
    assert "text" not in state["rules"]["fp"]
    assert (await _all_shard_rules(storage))["fp"]["rule_id"] == "rule-9"


@pytest.mark.asyncio
async def test_perpetual_drain_old_device_repopulates(tmp_path):
    """Mixed-version hazard: an old-version device re-unions fat rules into the main file;
    the next new-version load/save must drain them AGAIN (drain is perpetual, not one-shot)."""
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/state.json",
        json.dumps({"sessions": {}, "totals": {}, "rules": dict(LEGACY_RULES)}),
        overwrite=True,
    )
    await svc._save_state(await svc._load_state())
    assert (await _read_json(storage, "consolidation/state.json"))["rules"] == {}

    # Old device merges its view and writes fat rules back into the main key
    main = await _read_json(storage, "consolidation/state.json")
    main["rules"] = {"lfp1": dict(LEGACY_RULES["lfp1"])}
    await storage.store("consolidation/state.json", json.dumps(main), overwrite=True)

    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    assert set(state["rules"]) == {"lfp1", "lfp2"}  # union: re-populated legacy + v2
    await svc._save_state(state)
    assert (await _read_json(storage, "consolidation/state.json"))["rules"] == {}
    assert set(await _all_shard_rules(storage)) == {"lfp1", "lfp2"}  # nothing lost


@pytest.mark.asyncio
async def test_touched_rules_union_cas_preserves_remote(tmp_path):
    """Union CAS: a concurrent device's entry already in a shard is never overwritten away;
    our touched entry merges alongside it."""
    svc, storage = _svc(tmp_path)
    # Seed a remote entry through migration, then simulate a concurrent remote writer.
    await storage.store(
        "consolidation/state.json",
        json.dumps({"rules": {"00remote": {"rule_id": "rule-remote", "member_ids": [], "created_at": 5}}}),
        overwrite=True,
    )
    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    state["rules"]["00new"] = {"rule_id": "rule-new", "member_ids": ["x"], "created_at": 6}
    svc._touched_rules.add("00new")
    assert await svc._save_rules_split(state) is True
    shards = await _all_shard_rules(storage)
    assert set(shards) == {"00remote", "00new"}
    assert shards["00remote"]["rule_id"] == "rule-remote"
    assert shards["00new"]["member_hashes"] == sorted(_hash_set(["x"]))


@pytest.mark.asyncio
async def test_gc_prunes_v2_shards_and_leaves_v1_for_rollback(tmp_path):
    svc, storage = _svc(tmp_path, live_ids={"rule-live"})
    pruned_main = {"rule_id": "rule-dead", "status": "superseded"}
    pruned_v1 = {"rule_id": "rule-dead2", "status": "superseded"}
    keep = {"rule_id": "rule-live", "member_ids": ["k"], "created_at": 3}
    await storage.store(
        "consolidation/state.json", json.dumps({"rules": {"pm": pruned_main}, "tasks": {}}), overwrite=True
    )
    await storage.store(
        "consolidation/rules-state.json", json.dumps({"rules": {"ps": pruned_v1, "keep": keep}}), overwrite=True
    )
    out = await svc.gc(dry_run=False)
    assert out["written"] is True
    assert set(out["rules_pruned"]) == {"pm", "ps"}
    main = await _read_json(storage, "consolidation/state.json")
    assert main["rules"] == {}
    assert set(await _all_shard_rules(storage)) == {"keep"}
    # v1 legacy is migration input/rollback only: gc must not mutate it.
    v1 = await _read_json(storage, "consolidation/rules-state.json")
    assert set(v1["rules"]) == {"ps", "keep"}


@pytest.mark.asyncio
async def test_shard_write_failure_preserves_main_rules(tmp_path):
    """Fail-safe: when a shard write cannot land (3 CAS collisions), the main file must
    KEEP its legacy rules instead of wiping them (no silent loss)."""
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/state.json",
        json.dumps({"sessions": {}, "totals": {}, "rules": dict(LEGACY_RULES)}),
        overwrite=True,
    )
    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)  # creates shards + manifest
    state["rules"]["lfp1"]["polarity"] = "changed"
    svc._touched_rules.add("lfp1")

    shard_path = svc._rule_shard_path(svc._rule_shard_id("lfp1"))

    async def boom(path, body, etag):
        if path == shard_path:
            return False, etag
        return await original(path, body, etag)

    original = storage.put_if_match
    storage.put_if_match = boom
    try:
        await svc._save_state(state)
    finally:
        storage.put_if_match = original

    main = await _read_json(storage, "consolidation/state.json")
    assert "lfp1" in main["rules"]  # not wiped after failed shard write


@pytest.mark.asyncio
async def test_split_slim_entry_wins_over_drained_fat_duplicate(tmp_path):
    """v2-wins invariant on the WRITE side: an old-version device re-populates the main key
    with a FAT copy of a fingerprint that already has a NEWER v2 entry carrying
    status=superseded -- the drained fat copy must fill only absent keys, never overwrite
    the canonical entry's markers."""
    svc, storage = _svc(tmp_path)
    slim = {
        "rule_id": "rule-9",
        "member_ids": ["a0"],
        "prompt_version": "x",
        "polarity": "positive",
        "created_at": 9,
        "status": "superseded",
        "superseded_by": "fp-new",
    }
    fat = dict(LEGACY_RULES["lfp1"])
    await storage.store(
        "consolidation/state.json", json.dumps({"sessions": {}, "totals": {}, "rules": {"fp": fat}}), overwrite=True
    )
    await storage.store("consolidation/rules-state.json", json.dumps({"rules": {"fp": slim}}), overwrite=True)

    state = await svc._load_state()
    await svc._save_state(state)

    shards = await _all_shard_rules(storage)
    assert shards["fp"]["status"] == "superseded"
    assert shards["fp"]["rule_id"] == "rule-9"
    assert "text" not in shards["fp"]


@pytest.mark.asyncio
async def test_remote_rules_written_after_load_are_preserved(tmp_path):
    """F1 race pin: an old-version device's rule entry written to main BETWEEN our load and
    our CAS was never drained -- the wipe must preserve it, and the next round must drain it
    into a v2 shard."""
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/state.json",
        json.dumps({"sessions": {}, "totals": {}, "rules": dict(LEGACY_RULES)}),
        overwrite=True,
    )
    state = await svc._load_state()
    main = await _read_json(storage, "consolidation/state.json")
    main["rules"]["X"] = {"rule_id": "rule-x", "member_ids": ["x"], "created_at": 7}
    await storage.store("consolidation/state.json", json.dumps(main), overwrite=True)

    await svc._save_state(state)

    main_after = await _read_json(storage, "consolidation/state.json")
    assert set(main_after["rules"]) == {"X"}  # drained legacy wiped; unknown X preserved
    assert set(await _all_shard_rules(storage)) == {"lfp1", "lfp2"}  # X not yet in v2
    state2 = await svc._load_state()
    await svc._save_state(state2)
    assert (await _read_json(storage, "consolidation/state.json"))["rules"] == {}
    assert "X" in (await _all_shard_rules(storage))


@pytest.mark.asyncio
async def test_member_payload_is_compact_and_roundtrips(tmp_path):
    svc, _ = _svc(tmp_path)
    encoded = svc._encode_rule_entry(dict(LEGACY_RULES["lfp1"]))
    raw = base64.b64decode(encoded["m"], validate=True)
    assert len(raw) == 3 * RULES_MEMBER_HASH_BYTES
    decoded = svc._decode_rule_entry(encoded)
    assert decoded["member_hashes"] == sorted(_hash_set(["a0", "a1", "a2"]))
    assert "text" not in decoded and "member_ids" not in decoded


@pytest.mark.asyncio
async def test_failed_migration_never_creates_manifest(tmp_path):
    """A failed shard during initial migration must not let a later partial save create the
    manifest: once the manifest exists, v1-only entries would become invisible forever."""
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/state.json",
        json.dumps({"sessions": {}, "totals": {}, "rules": {"cc1": {"rule_id": "rule-cc", "member_ids": ["c"]}}}),
        overwrite=True,
    )
    await storage.store(
        "consolidation/rules-state.json",
        json.dumps(
            {
                "rules": {
                    "aa1": {"rule_id": "rule-aa", "member_ids": ["a"]},
                    "bb1": {"rule_id": "rule-bb", "member_ids": ["b"]},
                }
            }
        ),
        overwrite=True,
    )
    state = await svc._load_state()
    bad_shard = svc._rule_shard_path(svc._rule_shard_id("aa1"))
    original_put_if_absent = storage.put_if_absent

    async def fail_aa(path, body):
        if path == bad_shard:
            return False
        return await original_put_if_absent(path, body)

    storage.put_if_absent = fail_aa
    try:
        await svc._save_state(state)
    finally:
        storage.put_if_absent = original_put_if_absent

    assert not await _exists(storage, RULES_V2_MANIFEST)
    main = await _read_json(storage, "consolidation/state.json")
    assert set(main["rules"]) == {"cc1"}  # split failed -> main legacy preserved
    v1 = await _read_json(storage, "consolidation/rules-state.json")
    assert set(v1["rules"]) == {"aa1", "bb1"}  # migration input untouched

    state2 = await svc._load_state()
    await svc._save_state(state2)
    assert await _exists(storage, RULES_V2_MANIFEST)
    assert set(await _all_shard_rules(storage)) == {"aa1", "bb1", "cc1"}


@pytest.mark.asyncio
async def test_failed_shard_write_drops_caches(tmp_path):
    """A failed shard CAS invalidates both the full cache and the per-shard cache: entries
    are mutated in place by flows, and a stale shard cache would serve unpersisted data."""
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/state.json",
        json.dumps({"rules": {"00fp1": {"rule_id": "rule-1", "member_ids": ["a0"]}}}),
        overwrite=True,
    )
    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    state["rules"]["00fp1"]["alias_fps"] = ["RAWFP"]
    svc._touched_rules.add("00fp1")

    shard_path = svc._rule_shard_path(svc._rule_shard_id("00fp1"))
    original_put_if_match = storage.put_if_match

    async def conflict(path, body, etag):
        if path == shard_path:
            return False, etag
        return await original_put_if_match(path, body, etag)

    storage.put_if_match = conflict
    try:
        assert await svc._save_rules_split(state) is False
    finally:
        storage.put_if_match = original_put_if_match

    assert svc._rules_cache is None
    assert svc._rules_shard_cache == {}
    assert svc._rules_shard_etags == {}

    state2 = await svc._load_state()
    await svc._ensure_rules_loaded(state2)
    assert "alias_fps" not in state2["rules"]["00fp1"]  # disk truth, not the failed mutation


@pytest.mark.asyncio
async def test_external_manifest_clears_stale_migration_flag(tmp_path):
    """A concurrent device can finish migration while our flag is still False. The next
    manifest-present load must allow saves again, or this process would silently stall."""
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/state.json",
        json.dumps({"rules": {"aa1": {"rule_id": "rule-aa", "member_ids": ["a"]}}}),
        overwrite=True,
    )
    svc._rules_migration_ok = False
    await storage.store(
        RULES_V2_MANIFEST,
        json.dumps({"schema": 2, "shards": 64, "hash_bytes": 8, "created_at": 1}),
        overwrite=True,
    )
    state = await svc._load_state()
    await svc._ensure_rules_loaded(state)
    assert svc._rules_migration_ok is True

    state["rules"]["newfp"] = {"rule_id": "rule-new", "member_ids": ["n"]}
    svc._touched_rules.add("newfp")
    assert await svc._save_rules_split(state) is True
    assert "newfp" in await _all_shard_rules(storage)
