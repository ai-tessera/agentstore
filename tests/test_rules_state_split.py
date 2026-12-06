"""Rules-state split (2b, 2026-12-04): perpetual drain of the main state.json legacy
"rules" key into consolidation/rules-state.json via union CAS; gc prunes both files.

False-green guards: every drain assertion reads the FILES BACK from storage (not the
in-memory state dict), and the mixed-version case proves legacy entries re-populated by an
old-version device are drained again on the next save.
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
async def test_drain_legacy_to_split_and_wipe_main(tmp_path):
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
    assert main["rules"] == {}  # main wiped after successful split write
    split = await _read_json(storage, "consolidation/rules-state.json")
    assert set(split["rules"]) == {"lfp1", "lfp2"}  # drained copy landed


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
    await svc._ensure_rules_loaded(state)  # lazy union moved out of _load_state (etag-cached)
    assert set(state["rules"]) == {"lfp1", "lfp2"}  # union: re-populated legacy + split
    await svc._save_state(state)
    assert (await _read_json(storage, "consolidation/state.json"))["rules"] == {}
    split = await _read_json(storage, "consolidation/rules-state.json")
    assert set(split["rules"]) == {"lfp1", "lfp2"}  # nothing lost


@pytest.mark.asyncio
async def test_split_wins_on_fingerprint_collision(tmp_path):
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
    await svc._ensure_rules_loaded(state)  # lazy union moved out of _load_state (etag-cached)
    assert state["rules"]["fp"]["rule_id"] == "rule-9"  # split (canonical target) wins
    assert "text" not in state["rules"]["fp"]


@pytest.mark.asyncio
async def test_touched_rules_union_cas_preserves_remote(tmp_path):
    """Union CAS: a concurrent device's entry already in the split file is never overwritten
    away; our touched entry merges alongside it."""
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/rules-state.json",
        json.dumps({"rules": {"remote_fp": {"rule_id": "rule-remote", "member_ids": [], "created_at": 5}}}),
        overwrite=True,
    )
    state = {
        "sessions": {},
        "totals": {},
        "rules": {"new_fp": {"rule_id": "rule-new", "member_ids": ["x"], "created_at": 6}},
    }
    svc._drained_legacy_rules = {}
    svc._touched_rules.add("new_fp")
    assert await svc._save_rules_split(state) is True
    split = await _read_json(storage, "consolidation/rules-state.json")
    assert set(split["rules"]) == {"remote_fp", "new_fp"}


@pytest.mark.asyncio
async def test_gc_prunes_both_files(tmp_path):
    svc, storage = _svc(tmp_path, live_ids={"rule-live"})
    pruned_main = {"rule_id": "rule-dead", "status": "superseded"}
    pruned_split = {"rule_id": "rule-dead2", "status": "superseded"}
    keep = {"rule_id": "rule-live", "member_ids": ["k"], "created_at": 3}
    await storage.store(
        "consolidation/state.json", json.dumps({"rules": {"pm": pruned_main}, "tasks": {}}), overwrite=True
    )
    await storage.store(
        "consolidation/rules-state.json", json.dumps({"rules": {"ps": pruned_split, "keep": keep}}), overwrite=True
    )
    out = await svc.gc(dry_run=False)
    assert out["written"] is True
    assert set(out["rules_pruned"]) == {"pm", "ps"}
    main = await _read_json(storage, "consolidation/state.json")
    split = await _read_json(storage, "consolidation/rules-state.json")
    assert main["rules"] == {}
    assert set(split["rules"]) == {"keep"}  # live entry preserved


@pytest.mark.asyncio
async def test_split_write_failure_preserves_main_rules(tmp_path):
    """Fail-safe: when the split write cannot land (3 CAS collisions), the main file must
    KEEP its legacy rules instead of wiping them (no silent loss)."""
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/state.json",
        json.dumps({"sessions": {}, "totals": {}, "rules": dict(LEGACY_RULES)}),
        overwrite=True,
    )
    state = await svc._load_state()
    # Pre-create the split file so _save_rules_split takes the put_if_match path (a missing
    # file would go through put_if_absent and the CAS mock would never engage).
    await storage.store("consolidation/rules-state.json", json.dumps({"rules": {}}), overwrite=True)

    async def boom(path, body, etag):
        # Fail ONLY the split-file CAS; delegate everything else so the main state.json
        # CAS succeeds -- otherwise the main write also fails and the assertion below would
        # pass even if the production code wiped main rules unconditionally (false green).
        if path == "consolidation/rules-state.json":
            return False, etag
        return await original(path, body, etag)

    original = storage.put_if_match
    storage.put_if_match = boom  # split CAS always conflicts
    try:
        await svc._save_state(state)
    finally:
        storage.put_if_match = original

    main = await _read_json(storage, "consolidation/state.json")
    assert set(main["rules"]) == {"lfp1", "lfp2"}  # legacy preserved for self-heal


@pytest.mark.asyncio
async def test_split_slim_entry_wins_over_drained_fat_duplicate(tmp_path):
    """Split-wins invariant on the WRITE side: an old-version device re-populates the main
    key with a FAT copy of a fingerprint that already has a NEWER slim entry in the split
    (carrying status=superseded) -- the drained fat copy must fill only absent keys, never
    overwrite the slim entry's markers."""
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
    fat = dict(LEGACY_RULES["lfp1"])  # same fingerprint, fat shape, no status marker
    await storage.store(
        "consolidation/state.json", json.dumps({"sessions": {}, "totals": {}, "rules": {"fp": fat}}), overwrite=True
    )
    await storage.store("consolidation/rules-state.json", json.dumps({"rules": {"fp": slim}}), overwrite=True)

    state = await svc._load_state()
    await svc._save_state(state)

    split = await _read_json(storage, "consolidation/rules-state.json")
    assert split["rules"]["fp"]["status"] == "superseded"  # slim markers preserved
    assert split["rules"]["fp"]["rule_id"] == "rule-9"
    assert "text" not in split["rules"]["fp"]


@pytest.mark.asyncio
async def test_remote_rules_written_after_load_are_preserved(tmp_path):
    """F1 race pin: an old-version device's rule entry written to main BETWEEN our load and
    our CAS was never drained -- the wipe must preserve it (not silently lose it), and the
    next round must drain it into the split file."""
    svc, storage = _svc(tmp_path)
    await storage.store(
        "consolidation/state.json",
        json.dumps({"sessions": {}, "totals": {}, "rules": dict(LEGACY_RULES)}),
        overwrite=True,
    )
    state = await svc._load_state()
    # Old device appends X to the main rules key before our save lands
    main = await _read_json(storage, "consolidation/state.json")
    main["rules"]["X"] = {"rule_id": "rule-x", "member_ids": ["x"], "created_at": 7}
    await storage.store("consolidation/state.json", json.dumps(main), overwrite=True)

    await svc._save_state(state)

    main_after = await _read_json(storage, "consolidation/state.json")
    assert set(main_after["rules"]) == {"X"}  # drained legacy wiped; unknown X preserved
    split = await _read_json(storage, "consolidation/rules-state.json")
    assert set(split["rules"]) == {"lfp1", "lfp2"}  # X not yet in split
    # Next round: X shows up as legacy and is drained
    state2 = await svc._load_state()
    await svc._save_state(state2)
    assert (await _read_json(storage, "consolidation/state.json"))["rules"] == {}
    assert "X" in (await _read_json(storage, "consolidation/rules-state.json"))["rules"]
