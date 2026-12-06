"""Profile layer tests (phase 2, pland #34): profile.py units + _profiles_pass behavior."""

import json

import pytest

from agentstore.consolidation_service import ConsolidationService
from agentstore.llm_client import AgentStoreConfig
from agentstore.models import MemoryItem, SearchResult
from agentstore.profile import (
    build_profile_prompt,
    classify_profile,
    entity_mentions,
    extract_speaker_counts,
    normalize_entity_key,
    parse_profile_output,
    profile_fingerprint,
    render_profile_text,
)
from agentstore.storage.factory import get_file_storage

# ---------- profile.py pure units ----------


def test_normalize_entity_key():
    assert normalize_entity_key("  John   Doe ") == "john doe"
    assert normalize_entity_key("CAROLINE") == "caroline"


def test_extract_speaker_counts_prefixes_and_exclusions():
    msgs = [
        {"role": "user", "content": "Caroline: I went hiking."},
        {"role": "assistant", "content": "Melanie: Sounds fun!\nCaroline: It was."},
        {"role": "user", "content": "User: not a persona\nAssistant: not either\njust text"},
    ]
    counts = extract_speaker_counts(msgs)
    assert counts == {"Caroline": 2, "Melanie": 1}


def test_entity_mentions_word_boundary():
    mems = [
        {"id": "1", "memory": "Caroline attended a support group"},
        {"id": "2", "memory": "Carolinesque stuff should not match"},
        {"id": "3", "memory": "Melanie spoke with Caroline yesterday"},
    ]
    hits = entity_mentions(mems, "Caroline")
    assert [h["id"] for h in hits] == ["1", "3"]


def test_parse_profile_output_robustness():
    good = (
        '{"headline": "h", "traits": [{"trait": "X appears patient (she ...)", '
        '"confidence": "high", "evidence": [0, 2]}]}'
    )
    parsed = parse_profile_output(good)
    assert parsed["traits"][0]["evidence"] == [0, 2]
    assert parse_profile_output("not json") is None
    assert parse_profile_output('{"traits": "nope"}') is None
    # bad-confidence traits are dropped, good ones kept
    mixed = (
        '{"traits": [{"trait": "a", "confidence": "maybe", "evidence": [0]}, '
        '{"trait": "b", "confidence": "low", "evidence": [1]}]}'
    )
    assert [t["trait"] for t in parse_profile_output(mixed)["traits"]] == ["b"]


def test_classify_profile_threshold():
    rich = {"traits": [{"trait": "t", "confidence": "medium", "evidence": [0, 1]}]}
    thin = {"traits": [{"trait": "t", "confidence": "low", "evidence": [0]}]}
    assert classify_profile(rich, 2) == "profile"
    assert classify_profile(thin, 2) == "candidate"
    assert classify_profile({"traits": []}, 2) == "candidate"


def test_profile_fingerprint_order_independent():
    assert profile_fingerprint(["b", "a"]) == profile_fingerprint(["a", "b"]) != profile_fingerprint(["a", "c"])


def test_render_and_prompt_shape():
    parsed = {
        "headline": "A calm person",
        "traits": [{"trait": "X appears patient", "confidence": "high", "evidence": [0]}],
    }
    text = render_profile_text("X", parsed)
    assert "Persona profile for X" in text and "[high]" in text
    prompt = build_profile_prompt("X", ["note one", "note two"])
    assert "[0] note one" in prompt and "EVIDENCE REQUIRED" in prompt


# ---------- _profiles_pass service-level ----------

_CONFIG_PATH = __import__("os").path.join(__import__("os").path.dirname(__file__), "test_config.yaml")

_PROFILES_CFG = {"enabled": True, "min_mentions": 2, "min_evidence": 2, "max_entities_per_round": 5, "max_memories": 50}


class _FakeMemory:
    def __init__(self):
        self.adds = []

    def add(self, **kwargs):
        self.adds.append(kwargs)
        return {"results": [{"id": f"prof{len(self.adds)}"}]}


class _FakeService:
    def __init__(self, storage, memories):
        self._storage = storage
        self._memory = _FakeMemory()
        self._canonical_user_id = "default"
        self._usage = None
        self._memories = memories
        self.deleted: list[str] = []

    async def get_all_memories(self, user_id: str):
        return SearchResult(results=list(self._memories), total=len(self._memories))

    async def delete_memory(self, memory_id: str):
        self.deleted.append(memory_id)


def _fact(mid, text, scope="locomo_0_test"):
    return MemoryItem(id=mid, memory=text, user_id="default", metadata={"type": "memory", "app_id": scope})


async def _write_recall(storage, sid, texts):
    body = json.dumps({"messages": [{"role": "user", "content": t} for t in texts]})
    await storage.store(f"recall/default/{sid}/messages.json", body, overwrite=True)


def _make_svc(tmp_path, memories):
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    service = _FakeService(storage, memories)
    svc = ConsolidationService(AgentStoreConfig(_CONFIG_PATH), service)
    svc._profiles_cfg = dict(_PROFILES_CFG)
    svc._delay = 0
    return svc, service


_LLM_OK = json.dumps(
    {
        "headline": "An artist who values family",
        "traits": [
            {
                "trait": "Caroline appears to value art as self-expression (she painted murals and stained glass)",
                "confidence": "high",
                "evidence": [0, 1],
            },
            {
                "trait": "Caroline seems family-oriented (she visits her grandmother often)",
                "confidence": "medium",
                "evidence": [2],
            },
        ],
    }
)


@pytest.mark.asyncio
async def test_profiles_pass_disabled_by_default(tmp_path):
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    svc = ConsolidationService(AgentStoreConfig(_CONFIG_PATH), _FakeService(storage, []))
    out = await svc._profiles_pass({})
    assert out["ran"] is False and "disabled" in out["reason"]


@pytest.mark.asyncio
async def test_profiles_pass_generates_profile(tmp_path):
    memories = [
        _fact("m1", "Caroline painted a mural for the community center"),
        _fact("m2", "Caroline made a stained glass window"),
        _fact("m3", "Caroline visits her grandmother in Sweden every summer"),
        _fact("m4", "Melanie joined a book club"),
    ]
    svc, service = _make_svc(tmp_path, memories)
    await _write_recall(svc._storage, "s1", ["Caroline: hi", "Melanie: hello"])
    svc._call_llm = lambda prompt: _LLM_OK

    out = await svc._profiles_pass({})
    assert out["generated"] == 1
    assert len(service._memory.adds) == 1
    meta = service._memory.adds[0]["metadata"]
    assert meta["type"] == "profile"
    assert meta["entity_name"] == "Caroline"
    assert meta["app_id"] == "locomo_0_test"
    assert set(meta["refs"]) == {"m1", "m2", "m3"}


@pytest.mark.asyncio
async def test_profiles_pass_idempotent_skip(tmp_path):
    memories = [
        _fact("m1", "Caroline painted a mural"),
        _fact("m2", "Caroline made stained glass"),
    ]
    svc, service = _make_svc(tmp_path, memories)
    await _write_recall(svc._storage, "s1", ["Caroline: a", "Caroline: b"])
    svc._call_llm = lambda prompt: _LLM_OK
    state = {}
    out1 = await svc._profiles_pass(state)
    assert out1["generated"] == 1
    out2 = await svc._profiles_pass(state)
    assert out2["skipped"] == 1 and len(service._memory.adds) == 1  # no second LLM call / write


@pytest.mark.asyncio
async def test_profiles_pass_replace_fail_closed(tmp_path):
    memories = [
        _fact("m1", "Caroline painted a mural"),
        _fact("m2", "Caroline made stained glass"),
    ]
    svc, service = _make_svc(tmp_path, memories)
    await _write_recall(svc._storage, "s1", ["Caroline: a", "Caroline: b"])
    svc._call_llm = lambda prompt: _LLM_OK
    state = {}
    await svc._profiles_pass(state)
    old_id = service._memory.adds[0]["metadata"] and "prof1"

    # evidence changed -> regenerate: old page deleted first, then new added
    memories.append(_fact("m3", "Caroline adopted a cat"))
    out = await svc._profiles_pass(state)
    assert out["refreshed"] == 1 and service.deleted == [old_id]

    # delete failure -> no add (never two live pages)
    memories.append(_fact("m4", "Caroline learned piano"))

    async def boom(_id):
        raise RuntimeError("s3 timeout")

    service.delete_memory = boom
    adds_before = len(service._memory.adds)
    out = await svc._profiles_pass(state)
    assert out["failed"] == 1 and len(service._memory.adds) == adds_before


@pytest.mark.asyncio
async def test_profiles_pass_candidate_on_thin_evidence(tmp_path):
    memories = [
        _fact("m1", "Caroline painted a mural"),
        _fact("m2", "Caroline made stained glass"),
    ]
    svc, service = _make_svc(tmp_path, memories)
    await _write_recall(svc._storage, "s1", ["Caroline: a", "Caroline: b"])
    svc._call_llm = lambda prompt: json.dumps(
        {"headline": "h", "traits": [{"trait": "t", "confidence": "low", "evidence": [0]}]}
    )
    out = await svc._profiles_pass({})
    assert out["candidates"] == 1 and service._memory.adds[0]["metadata"]["type"] == "candidate"


@pytest.mark.asyncio
async def test_profiles_pass_scoped_by_app_id(tmp_path):
    # "John" appears in two namespaces; each scope gets its own page
    memories = [
        _fact("a1", "John runs a charity in his neighborhood", "locomo_2_x"),
        _fact("a2", "John does yoga every morning", "locomo_2_x"),
        _fact("b1", "John plays professional basketball", "locomo_4_x"),
        _fact("b2", "John signed with the Minnesota Wolves", "locomo_4_x"),
    ]
    svc, service = _make_svc(tmp_path, memories)
    await _write_recall(svc._storage, "s1", ["John: hi", "John: hello"])
    svc._call_llm = lambda prompt: _LLM_OK
    out = await svc._profiles_pass({})
    assert out["generated"] == 2
    scopes = {a["metadata"]["app_id"] for a in service._memory.adds}
    assert scopes == {"locomo_2_x", "locomo_4_x"}
