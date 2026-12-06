"""Phase-2 retrieval bucketing tests (pland #34): profile channel appended after facts."""

import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.storage.factory import get_file_storage

_CONFIG = """
storage:
  backend: local
  path: {store}
vector_store:
  provider: qdrant
  qdrant:
    path: {qdrant}
    collection_name: t
    embedding_model_dims: 1024
llm:
  provider: openai
  config:
    model: dummy
    openai_base_url: http://127.0.0.1:9
    api_key: dummy
embedder:
  provider: fastembed
  config:
    model: intfloat/multilingual-e5-large
memory:
  include_profiles: {include_profiles}
  profiles_top_m: 2
  profiles_max_chars: 100
"""

_FACT = {"id": "f1", "memory": "Caroline attended a support group", "score": 0.9, "metadata": {"type": "memory"}}
_PROFILE = {
    "id": "p1",
    "memory": "Persona profile for Caroline: LGBTQ+ advocate...",
    "score": 0.8,
    "metadata": {"type": "profile", "refs": ["f1"]},
}
_STRAY_PROFILE = {
    "id": "p9",
    "memory": "Persona profile for X: stray in fact channel",
    "score": 0.99,
    "metadata": {"type": "profile"},
}


class _FakeMemory:
    """search() routes by filters: AND[type=profile] -> profile channel, else facts."""

    def __init__(self, profile_hits=None, fail_profiles=False, stray_in_facts=False):
        self.profile_hits = profile_hits if profile_hits is not None else [_PROFILE]
        self.fail_profiles = fail_profiles
        self.stray_in_facts = stray_in_facts
        self.calls: list[dict] = []

    def search(self, query, filters, top_k, **kw):
        self.calls.append({"query": query, "filters": filters, "top_k": top_k})
        clauses = (filters or {}).get("AND") or []
        is_profile = any(c.get("type") == "profile" for c in clauses if isinstance(c, dict))
        if is_profile:
            if self.fail_profiles:
                raise RuntimeError("backend down")
            return {"results": list(self.profile_hits)[:top_k]}
        facts = [dict(_FACT, id=f"f{i}", memory=f"fact {i}: a group") for i in range(top_k)]
        if self.stray_in_facts:
            facts.insert(0, dict(_STRAY_PROFILE))
        return {"results": facts}


def _svc(tmp_path, monkeypatch, include_profiles=True, fake=None):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        _CONFIG.format(
            store=str(tmp_path / "s"), qdrant=str(tmp_path / "q"), include_profiles=str(include_profiles).lower()
        )
    )
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    monkeypatch.setattr(svc, "_memory", fake or _FakeMemory())
    monkeypatch.setattr(svc, "_storage", get_file_storage(backend="local", storage_path=str(tmp_path / "store")))
    return svc


@pytest.mark.asyncio
async def test_profiles_appended_after_facts(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch)
    res = await svc.search_memory("religion?", "u", top_k=3)
    types = [m.metadata.get("type") for m in res.results]
    assert types == ["memory", "memory", "memory", "profile"]  # facts first, profile appended
    assert res.results[-1].refs == ["f1"]


@pytest.mark.asyncio
async def test_profiles_default_off(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch, include_profiles=False)
    res = await svc.search_memory("religion?", "u", top_k=3)
    assert all(m.metadata.get("type") == "memory" for m in res.results)


@pytest.mark.asyncio
async def test_include_profiles_per_call_override(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch, include_profiles=False)
    res = await svc.search_memory("religion?", "u", top_k=1, include_profiles=True)
    assert res.results[-1].metadata["type"] == "profile"
    svc2 = _svc(tmp_path, monkeypatch, include_profiles=True)
    res2 = await svc2.search_memory("religion?", "u", top_k=1, include_profiles=False)
    assert all(m.metadata.get("type") == "memory" for m in res2.results)


@pytest.mark.asyncio
async def test_profile_channel_failure_never_breaks_facts(tmp_path, monkeypatch):
    svc = _svc(tmp_path, monkeypatch, fake=_FakeMemory(fail_profiles=True))
    res = await svc.search_memory("religion?", "u", top_k=2)
    assert [m.id for m in res.results] == ["f0", "f1"]


@pytest.mark.asyncio
async def test_profile_budget_and_top_m(tmp_path, monkeypatch):
    big = dict(_PROFILE, id="p2", memory="x" * 200)  # exceeds 100-char budget -> truncated, not skipped
    svc = _svc(tmp_path, monkeypatch, fake=_FakeMemory(profile_hits=[_PROFILE, big, dict(_PROFILE, id="p3")]))
    res = await svc.search_memory("religion?", "u", top_k=1)
    ids = [m.id for m in res.results]
    assert "p1" in ids
    assert "p2" in ids  # truncated to fit the budget
    big_item = next(m for m in res.results if m.id == "p2")
    assert len(big_item.memory) <= 100 and big_item.memory.endswith("…")
    assert "p3" not in ids  # top_m=2 caps the profile query


@pytest.mark.asyncio
async def test_profile_channel_inherits_app_id_scope(tmp_path, monkeypatch):
    """Caller app_id filter (benchmark per-conv namespaces via shim) must scope profiles too."""
    fake = _FakeMemory()
    svc = _svc(tmp_path, monkeypatch, fake=fake)
    await svc.search_memory("q?", "u", top_k=1, filters={"AND": [{"app_id": "locomo_0_x"}]})
    profile_call = [
        c
        for c in fake.calls
        if any(isinstance(cl, dict) and cl.get("type") == "profile" for cl in (c["filters"].get("AND") or []))
    ]
    assert profile_call, "profile channel not queried"
    clauses = profile_call[0]["filters"]["AND"]
    assert {"type": "profile"} in clauses and {"app_id": "locomo_0_x"} in clauses


@pytest.mark.asyncio
async def test_profile_pages_leave_fact_channel_when_bucketing(tmp_path, monkeypatch):
    """Symmetric exclusion: with profiles on, type=profile/candidate items must not occupy
    fact slots (dilution), and the same page must never appear twice."""

    channel_page = dict(_PROFILE)
    fake = _FakeMemory(profile_hits=[channel_page], stray_in_facts=True)
    svc = _svc(tmp_path, monkeypatch, fake=fake)
    res = await svc.search_memory("q?", "u", top_k=3)
    ids = [m.id for m in res.results]
    assert "p9" not in ids  # stray profile ejected from the fact channel
    assert ids.count("p1") == 1  # appended once, no duplicate
    types = [m.metadata.get("type") for m in res.results]
    assert types[-1] == "profile" and types.count("profile") == 1


@pytest.mark.asyncio
async def test_profiles_pinned_to_survive_resorting_consumers(tmp_path, monkeypatch):
    """Score pinning: appended profiles score just below the top fact so a consumer that
    re-sorts by score and cuts at top-k cannot silently drop them (2026-11-16 incident)."""
    fake = _FakeMemory()
    svc = _svc(tmp_path, monkeypatch, fake=fake)
    res = await svc.search_memory("q?", "u", top_k=3)
    prof = res.results[-1]
    top_fact_score = max(m.score or 0 for m in res.results if (m.metadata or {}).get("type") == "memory")
    assert (prof.score or 0) == pytest.approx(top_fact_score - 1e-9)
    resort = sorted(res.results, key=lambda m: m.score or 0, reverse=True)
    # pinned at top-fact-minus-epsilon: survives any consumer cut that keeps the facts
    # (all facts tie at 0.9 here, so the profile lands right after them)
    assert resort.index(next(m for m in resort if m.id == "p1")) <= sum(
        1 for m in resort if (m.metadata or {}).get("type") == "memory"
    )
