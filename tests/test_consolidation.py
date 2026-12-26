"""ConsolidationService episode consolidation service tests (p6, all-deterministic fakes, no network)

Covers: pending determination (done/content change/prompt upgrade/failed retry/permanent failure),
single-session consolidation full flow (LLM canned → episode insert → state/audit), LLM failure retry and circuit breaker,
parse failure one inline retry, idle gating and force, status shape.
"""

import json
import os
import time

import pytest

from agentstore.consolidation_service import ConsolidationService
from agentstore.episode import PROMPT_VERSION
from agentstore.llm_client import AgentStoreConfig
from agentstore.storage.factory import get_file_storage

CONFIG = os.path.join(os.path.dirname(__file__), "test_config.yaml")


class FakeMemory:
    def __init__(self):
        self.adds = []

    def add(self, **kwargs):
        self.adds.append(kwargs)
        return {"results": [{"id": f"m{len(self.adds)}"}]}


class FakeService:
    def __init__(self, storage):
        self._storage = storage
        self._memory = FakeMemory()
        self._canonical_user_id = "default"
        self._episodes_store: dict = {}  # sid -> [{id, ...}], simulates consolidated episodes
        self.get_all_calls = 0  # episode-counter gate tests: assert zero-fetch when gate fails
        self._ep_count = 0  # episode-counter recount mock value (tests set as needed)
        self._ac_count = 0  # auto_capture-counter recount mock value (F1 gate tests)

    async def count_episode_memories(self, user_id: str):
        return self._ep_count

    async def count_auto_capture_memories(self, user_id: str):
        return self._ac_count

    async def get_session_episodes(self, user_id: str, session_id: str):
        return list(self._episodes_store.get(session_id, []))

    async def delete_memory(self, memory_id: str):
        for sid, eps in self._episodes_store.items():
            self._episodes_store[sid] = [e for e in eps if e["id"] != memory_id]

    async def get_all_memories(self, user_id: str):
        # Rules generalization pass dependency: defaults to no episodes (tests populate _all_memories as needed)
        from agentstore.models import SearchResult

        self.get_all_calls += 1
        return SearchResult(
            results=list(getattr(self, "_all_memories", [])), total=len(getattr(self, "_all_memories", []))
        )

    async def search_memory(self, query, user_id, top_k=10, filters=None, search_mode=None, bm25_k=1.5):
        from agentstore.models import SearchResult

        self._last_search_mode = search_mode
        return SearchResult(results=[], total=0)


@pytest.fixture
def env(tmp_path):
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    service = FakeService(storage)
    config = AgentStoreConfig(CONFIG)
    svc = ConsolidationService(config, service)
    svc._idle_seconds = 600
    svc._batch_size = 2
    svc._delay = 0
    return svc, service, storage


def _export(messages=None, directory="/work/proj", updated=1_700_000_000_000):
    return {
        "info": {"id": "ses_x", "directory": directory, "time": {"updated": updated}},
        "messages": messages
        or [
            {"info": {"role": "user"}, "parts": [{"type": "text", "text": "修复 401"}]},
            {
                "info": {"role": "assistant"},
                "parts": [
                    {
                        "type": "tool",
                        "tool": "bash",
                        "state": {
                            "status": "error",
                            "input": {"command": "curl /v1/models"},
                            "error": "401 Unauthorized",
                        },
                    },
                    {"type": "text", "text": "原因是 home 目录遗留旧配置覆盖了 key"},
                ],
            },
        ],
    }


async def _seed(storage, sid, updated=1_700_000_000_000, export=None):
    await storage.store(
        f"sessions/default/{sid}/export.json",
        json.dumps(export or _export(updated=updated), ensure_ascii=False),
        overwrite=True,
    )
    try:
        async with storage.open("sync/cursor.json") as f:
            cursor = json.loads(f.read().decode())
    except FileNotFoundError:
        cursor = {}
    cursor[sid] = {"updated": updated, "messages": 2, "synced_at": 1.0}
    await storage.store("sync/cursor.json", json.dumps(cursor), overwrite=True)


GOOD_LLM = '[{"goal": "修复 401", "outcome": "成功：home 目录遗留旧 opencode.json 覆盖 API key，移走后恢复（401 Unauthorized）", "lesson": "401 先查目录树遗留配置"}, {"goal": "跑通回归", "outcome": "成功：153 全过"}]'  # noqa: E501


class TestPendingSessions:
    @pytest.mark.asyncio
    async def test_new_session_is_pending(self, env):
        svc, _, storage = env
        await _seed(storage, "ses_a")
        pending = await svc._pending_sessions(await svc._load_state())
        assert [sid for sid, _ in pending] == ["ses_a"]

    @pytest.mark.asyncio
    async def test_done_skipped_but_content_change_repends(self, env):
        svc, _, storage = env
        await _seed(storage, "ses_a", updated=100)
        state = await svc._load_state()
        svc._mark(state, "ses_a", 100, "h1", "done", 2)
        assert await svc._pending_sessions(state) == []
        # Session has new messages (updated bump) → re-pending
        await _seed(storage, "ses_a", updated=200)
        assert [sid for sid, _ in await svc._pending_sessions(state)] == ["ses_a"]

    @pytest.mark.asyncio
    async def test_prompt_upgrade_repends(self, env):
        svc, _, storage = env
        await _seed(storage, "ses_a", updated=100)
        state = await svc._load_state()
        svc._mark(state, "ses_a", 100, "h1", "done", 2)
        state["sessions"]["ses_a"]["prompt_version"] = "ep0-old"
        assert [sid for sid, _ in await svc._pending_sessions(state)] == ["ses_a"]

    @pytest.mark.asyncio
    async def test_failed_retry_then_permanent(self, env):
        svc, _, storage = env
        await _seed(storage, "ses_a", updated=100)
        state = await svc._load_state()
        svc._mark(state, "ses_a", 100, "h1", "retry", 0, retries=1)
        assert len(await svc._pending_sessions(state)) == 1
        svc._mark(state, "ses_a", 100, "h1", "failed", 0, retries=3)
        assert await svc._pending_sessions(state) == []


class TestConsolidateOne:
    @pytest.mark.asyncio
    async def test_full_path_creates_episode_memories(self, env, monkeypatch):
        svc, service, storage = env
        await _seed(storage, "ses_a")
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        state = await svc._load_state()
        audit = await svc._consolidate_one("ses_a", 1_700_000_000_000, state)

        assert audit["status"] == "done" and audit["episodes"] == 2
        # Two infer=False direct writes, metadata with type=episode and deterministic fields
        assert len(service._memory.adds) == 2
        for call in service._memory.adds:
            assert call["infer"] is False
            meta = call["metadata"]
            assert meta["type"] == "episode"
            assert meta["scene"] == "/work/proj"  # Deterministic derivation, not LLM
            assert meta["session_id"] == "ses_a"
            assert meta["refs"]
        first = service._memory.adds[0]
        assert first["metadata"]["lesson"] == "401 先查目录树遗留配置"
        assert "lesson" not in service._memory.adds[1]["metadata"]  # No evidence, don't store
        assert first["metadata"]["episode_index"] == 0
        assert "[Episode] 修复 401" in first["messages"][0]["content"]
        assert "401 Unauthorized" in first["messages"][0]["content"]  # Error code verbatim
        assert state["sessions"]["ses_a"]["status"] == "done"
        assert state["sessions"]["ses_a"]["prompt_version"] == PROMPT_VERSION

    @pytest.mark.asyncio
    async def test_llm_error_marks_retry_then_permanent_failure(self, env, monkeypatch):
        svc, _, storage = env
        await _seed(storage, "ses_a")
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: (_ for _ in ()).throw(RuntimeError("网关 401")))
        state = await svc._load_state()
        audit = await svc._consolidate_one("ses_a", 100, state)
        assert audit["status"] == "failed"
        assert state["sessions"]["ses_a"]["status"] == "retry"
        assert state["sessions"]["ses_a"]["retries"] == 1
        # Sequential failures to limit → permanent failure
        for _ in range(2):
            audit = await svc._consolidate_one("ses_a", 100, state)
        assert state["sessions"]["ses_a"]["status"] == "failed"
        assert state["sessions"]["ses_a"]["retries"] == 3

    @pytest.mark.asyncio
    async def test_parse_failure_retries_once_inline(self, env, monkeypatch):
        """First output garbage, second normal → success this round (1 inline retry)"""
        svc, _, storage = env
        await _seed(storage, "ses_a")
        outputs = iter(["我想想……", GOOD_LLM])
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: next(outputs))
        state = await svc._load_state()
        audit = await svc._consolidate_one("ses_a", 100, state)
        assert audit["status"] == "done" and audit["episodes"] == 2

    @pytest.mark.asyncio
    async def test_reconsolidation_replaces_old_episodes(self, env, monkeypatch):
        """Session content changed triggers re-consolidation: delete old episodes first then write new (prevents old+new coexisting pollution in recall)"""
        svc, service, storage = env
        await _seed(storage, "ses_a", updated=100)
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        state = await svc._load_state()
        await svc._consolidate_one("ses_a", 100, state)
        # Simulate old episodes already in vector store (2 from first consolidation)
        service._episodes_store["ses_a"] = [{"id": "old1", "goal": "修复 401"}, {"id": "old2", "goal": "跑通回归"}]

        # Session has new messages (updated 100→200) → re-consolidate
        await _seed(storage, "ses_a", updated=200)
        audit = await svc._consolidate_one("ses_a", 200, state)
        assert audit.get("replaced") == 2  # Old 2 deleted
        assert service._episodes_store["ses_a"] == []
        assert audit["episodes"] == 2  # New 2 written

    @pytest.mark.asyncio
    async def test_retry_success_replaces_old_episodes(self, env, monkeypatch):
        """Gap A regression: a failed round rewrites rec.updated/prompt_version to the CURRENT
        version without touching stored episodes (:787 _mark). A later success at the same
        version must still delete the old-version episodes -- otherwise old+new coexist."""
        svc, service, storage = env
        await _seed(storage, "ses_a", updated=100)
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        state = await svc._load_state()
        # Simulate: older version distilled OK (episodes in store), session bumped to 100,
        # one LLM-failed round marked retry with the CURRENT version stamp
        service._episodes_store["ses_a"] = [{"id": "old1", "goal": "g1"}, {"id": "old2", "goal": "g2"}]
        svc._mark(state, "ses_a", 100, "h1", "retry", 0, retries=1)

        audit = await svc._consolidate_one("ses_a", 100, state)
        assert audit.get("replaced") == 2  # Old-version episodes deleted despite version match
        assert service._episodes_store["ses_a"] == []
        assert audit["episodes"] == 2
        assert state["sessions"]["ses_a"]["status"] == "done"

    @pytest.mark.asyncio
    async def test_first_time_failure_retry_with_empty_store(self, env, monkeypatch):
        """Guard: retry mark with NO stored episodes (first-time failure) must ingest cleanly --
        the status!=done replacement branch fires but finds nothing to delete."""
        svc, service, storage = env
        await _seed(storage, "ses_a", updated=100)
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        state = await svc._load_state()
        svc._mark(state, "ses_a", 100, "h1", "retry", 0, retries=1)

        audit = await svc._consolidate_one("ses_a", 100, state)
        assert "replaced" not in audit
        assert audit["episodes"] == 2
        assert len(service._memory.adds) == 2

    @pytest.mark.asyncio
    async def test_no_goal_sessions_skip_cleanly(self, env, monkeypatch):
        """Chat session: LLM returns empty array → skipped and marked done (no more retries)"""
        svc, _, storage = env
        await _seed(storage, "ses_chat")
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: "[]")
        state = await svc._load_state()
        audit = await svc._consolidate_one("ses_chat", 100, state)
        assert audit["status"] == "skipped" and audit["episodes"] == 0
        assert state["sessions"]["ses_chat"]["status"] == "done"


class TestBatchAndIdle:
    @pytest.mark.asyncio
    async def test_idle_gate_blocks_when_recent_activity(self, env, monkeypatch):
        svc, _, storage = env
        import time

        await _seed(storage, "ses_a", updated=int(time.time() * 1000))  # Just had activity
        result = await svc.consolidate_batch(force=False)
        assert result["ran"] is False
        assert "idle threshold not met" in result["reason"]

    @pytest.mark.asyncio
    async def test_force_runs_and_records_totals(self, env, monkeypatch):
        svc, service, storage = env
        await _seed(storage, "ses_a")
        await _seed(storage, "ses_b")
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        result = await svc.consolidate_batch(force=True)
        assert result["ran"] is True
        assert result["episodes"] == 4
        state = await svc._load_state()
        assert state["totals"]["runs"] == 1
        assert state["totals"]["episodes"] == 4
        # Audit file written to bucket
        files = await storage.list_files("audit", recursive=True)
        assert len(files) == 2

    @pytest.mark.asyncio
    async def test_batch_size_limits(self, env, monkeypatch):
        svc, _, storage = env
        for i in range(4):
            await _seed(storage, f"ses_{i}")
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: "[]")
        result = await svc.consolidate_batch(force=True)
        assert result["batch"] == 2 and result["pending"] == 4

    @pytest.mark.asyncio
    async def test_status_shape(self, env, monkeypatch):
        svc, _, storage = env
        await _seed(storage, "ses_a")
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        await svc.consolidate_batch(force=True)
        st = await svc.status()
        assert st["pending"] == 0
        assert st["by_status"]["done"] == 1
        assert st["totals"]["episodes"] == 2
        assert "next_run" in st

    @pytest.mark.asyncio
    async def test_batch_owns_progress_when_none_preset(self, env, monkeypatch):
        """retry --force etc. direct-call paths: batch acquires lock, creates own progress, cleans up after, records last_trigger"""
        svc, _, storage = env
        await _seed(storage, "ses_a")
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        assert svc._progress is None
        result = await svc.consolidate_batch(force=True, trigger="manual")
        assert result["ran"] is True
        assert svc._progress is None  # Owns mode: cleaned up after completion
        state = await svc._load_state()
        assert state["last_trigger"] == "manual"
        st = await svc.status()
        assert "running" not in st  # Ended, no in-progress entries

    @pytest.mark.asyncio
    async def test_batch_reuses_outer_progress(self, env, monkeypatch):
        """trigger/idle loop pre-appropriated path: batch reuses outer progress (doesn't overwrite trigger, not responsible for cleanup)"""
        svc, _, storage = env
        await _seed(storage, "ses_a")
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        svc._progress = svc._new_progress("manual")  # Simulate trigger() pre-appropriation
        outer = svc._progress
        await svc.consolidate_batch(force=True)
        assert svc._progress is outer  # Reusing same object (outer finally handles cleanup)
        assert svc._progress["trigger"] == "manual"  # Not overridden by batch default params
        svc._progress = None  # Simulate outer cleanup


class TestRetryImmediate:
    """retry --force async: immediate path goes through internal trigger() background execution (fix sync batch exceeding CLI 600s long connection)"""

    @staticmethod
    async def _seed_failed(storage, sid, max_retries):
        """Setup: directly write state file to construct permanently-failed session (bypass _save_state's _touched_sids whitelist merge semantics)"""
        body = {"sessions": {sid: {"status": "failed", "retries": max_retries}}, "totals": {"runs": 0, "episodes": 0}}
        await storage.store("consolidation/state.json", json.dumps(body), overwrite=True)

    @pytest.mark.asyncio
    async def test_immediate_triggers_async_round(self, env, monkeypatch):
        """After reset, immediately return triggered=True, background round completes session to done"""
        svc, _, storage = env
        await _seed(storage, "ses_a")
        await self._seed_failed(storage, "ses_a", svc._max_retries)
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        out = await svc.retry_failed(immediate=True)
        assert out["reset"] == 1
        assert out["triggered"] is True
        assert svc._progress is not None  # Round already started in background
        await svc._bg_task  # Wait for background round to finish
        state = await svc._load_state()
        assert state["sessions"]["ses_a"]["status"] == "done"
        assert svc._progress is None  # Cleaned up after finish

    @pytest.mark.asyncio
    async def test_immediate_refused_when_round_running(self, env):
        """While round is running: reset still takes effect, triggered=False with reason and progress, no duplicate trigger"""
        svc, _, storage = env
        await _seed(storage, "ses_a")
        await self._seed_failed(storage, "ses_a", svc._max_retries)
        svc._progress = svc._new_progress("auto")  # Simulate running round
        try:
            out = await svc.retry_failed(immediate=True)
        finally:
            svc._progress = None
        assert out["reset"] == 1
        assert out["triggered"] is False
        assert out.get("trigger_reason")
        # Reset itself persisted to state (status=retry for subsequent rounds to pick up)
        state = await svc._load_state()
        assert state["sessions"]["ses_a"]["status"] == "retry"


class TestNeighborMode:
    """BM25 pre-filter bucketing: neighbor_mode config → search_mode parameter passthrough"""

    def _seed_episodes(self, service, count=3):
        from agentstore.models import MemoryItem

        service._all_memories = [
            MemoryItem(
                id=f"ep_{i}",
                memory=f"测试 episode {i}",
                user_id="default",
                metadata={"type": "episode", "goal": f"goal {i}", "outcome": "success", "scene": "/work/proj"},
            )
            for i in range(count)
        ]

    @pytest.mark.asyncio
    async def test_default_vector_mode(self, env):
        svc, service, storage = env
        self._seed_episodes(service, 3)
        svc._rules_cfg["max_rules_per_cluster"] = 1
        svc._rules_cfg["neighbor_mode"] = "vector"
        await svc._rules_pass({"episodes": {}})
        assert service._last_search_mode is None, f"expected None, got {service._last_search_mode}"

    @pytest.mark.asyncio
    async def test_keyword_mode(self, env):
        svc, service, storage = env
        self._seed_episodes(service, 3)
        svc._rules_cfg["max_rules_per_cluster"] = 1
        svc._rules_cfg["neighbor_mode"] = "keyword"
        await svc._rules_pass({"episodes": {}})
        assert service._last_search_mode == "keyword", f"expected 'keyword', got {service._last_search_mode}"

    @pytest.mark.asyncio
    async def test_keyword_with_multi_rules(self, env):
        svc, service, storage = env
        self._seed_episodes(service, 5)
        svc._rules_cfg["max_rules_per_cluster"] = 2
        svc._rules_cfg["neighbor_mode"] = "keyword"
        await svc._rules_pass({"episodes": {}})
        assert service._last_search_mode == "keyword"


class TestDirectivesAbsorb:
    """D3/D2: directives member overlap absorption + raw-fp(alias_fps) idempotency

    Background (production evidence): cluster member drift → cluster fingerprint/topic naming drift → idempotency failure,
    synonymous directive rules regenerated hourly (o3 theme 6 dr1 entries, mem0 synonym rules ≥ 3).
    Fix: overlap ≥ max(3, 60%) reuse existing dr1 entry (no LLM burn / no new memory write);
    successful generalization/absorption records raw fp to alias_fps, member-unchanged rounds hit idempotently.
    """

    CANNED = (
        '[{"rule": "当需要生成验证提示时使用 o3 技巧构建提示词", "topic": "o3提示工程", "member_indices": [1, 2, 3]}]'
    )

    def _seed(self, service, monkeypatch):
        """3 auto_capture (2 sessions, shared CJK anchor "提示词工程") + mutual-knn search stub"""
        from agentstore.models import MemoryItem, SearchResult

        sessions = {"d1": "s1", "d2": "s2", "d3": "s1"}
        service._all_memories = [
            MemoryItem(
                id=i,
                memory=f"使用提示词工程生成验证提示词 {i}",
                user_id="default",
                metadata={"type": "auto_capture", "session_id": sessions[i], "scene": "/work/proj"},
            )
            for i in ("d1", "d2", "d3")
        ]

        async def _search(query, user_id=None, top_k=10, filters=None, search_mode=None, bm25_k=1.5):
            if filters and any(f.get("type") == "rule" for f in filters.get("AND", [])):
                return SearchResult(results=[], total=0)  # Rule dedup: no existing rules
            hits = [
                MemoryItem(id=m.id, memory=m.memory, user_id=m.user_id, score=0.9, metadata=m.metadata)
                for m in service._all_memories
                if m.memory != query
            ]
            return SearchResult(results=hits, total=len(hits))

        monkeypatch.setattr(service, "search_memory", _search)

    def _dr1_entry(self, member_ids, **over):
        e = {
            "rule_id": "m_exist",
            "text": "【规则】当需要生成验证提示时使用 o3 技巧",
            "polarity": "positive",
            "topic": "o3提示工程",
            "refs": list(member_ids),
            "member_ids": list(member_ids),
            "created_at": 1.0,
            "prompt_version": "dr1",
        }
        e.update(over)
        return e

    @pytest.mark.asyncio
    async def test_absorb_skips_llm(self, env, monkeypatch):
        """Overlap ≥ max(3, 60%): absorbed — zero LLM calls, no new memory, member_ids union, alias recorded"""
        svc, service, storage = env
        self._seed(service, monkeypatch)
        monkeypatch.setattr(svc, "_call_llm", lambda p: (_ for _ in ()).throw(AssertionError("吸收路径不应调 LLM")))
        state = {"rules": {"existfp1234567890": self._dr1_entry(["d0", "d1", "d2", "d3"])}}
        out = await svc._directives_pass(state)
        entry = state["rules"]["existfp1234567890"]
        assert out["generalized"] == 0
        assert service._memory.adds == []
        assert sorted(entry["member_ids"]) == ["d0", "d1", "d2", "d3"]
        from agentstore.rule import cluster_fingerprint

        assert cluster_fingerprint(["d1", "d2", "d3"]) in entry["alias_fps"]
        assert any("absorbed" in s["reason"] for s in out["skipped"])

    @pytest.mark.asyncio
    async def test_low_overlap_generalizes(self, env, monkeypatch):
        """Overlap < threshold: not absorbed, normal LLM generalization and write new rule"""
        svc, service, storage = env
        self._seed(service, monkeypatch)
        calls = []
        monkeypatch.setattr(svc, "_call_llm", lambda p: calls.append(p) or self.CANNED)
        state = {"rules": {"existfp1234567890": self._dr1_entry(["d1", "x1", "x2"])}}  # Overlap 1
        out = await svc._directives_pass(state)
        assert out["generalized"] == 1 and len(calls) == 1
        assert len(service._memory.adds) == 1

    @pytest.mark.asyncio
    async def test_raw_fp_idempotent_via_alias(self, env, monkeypatch):
        """D2: after successful generalization, raw fp recorded to alias_fps; same cluster second round idempotent skip, LLM call count unchanged"""
        svc, service, storage = env
        self._seed(service, monkeypatch)
        calls = []
        monkeypatch.setattr(svc, "_call_llm", lambda p: calls.append(p) or self.CANNED)
        state: dict = {}
        out1 = await svc._directives_pass(state)
        assert out1["generalized"] == 1 and len(calls) == 1
        out2 = await svc._directives_pass(state)
        assert out2["generalized"] == 0 and len(calls) == 1
        assert any("idempotent" in s["reason"] for s in out2["skipped"])

    @pytest.mark.asyncio
    async def test_rl1_entry_not_absorbed(self, env, monkeypatch):
        """Cross-pass isolation: rl1 entries not absorbed even with 100% overlap (rules pass has own donor logic)"""
        svc, service, storage = env
        self._seed(service, monkeypatch)
        calls = []
        monkeypatch.setattr(svc, "_call_llm", lambda p: calls.append(p) or self.CANNED)
        state = {"rules": {"rl1fp12345678901": self._dr1_entry(["d1", "d2", "d3"], prompt_version="rl1")}}
        out = await svc._directives_pass(state)
        assert out["generalized"] == 1 and len(calls) == 1

    @pytest.mark.asyncio
    async def test_superseded_entry_not_absorbed(self, env, monkeypatch):
        """Superseded entries not absorbed (replaced rules must not swallow new evidence)"""
        svc, service, storage = env
        self._seed(service, monkeypatch)
        calls = []
        monkeypatch.setattr(svc, "_call_llm", lambda p: calls.append(p) or self.CANNED)
        state = {"rules": {"existfp1234567890": self._dr1_entry(["d1", "d2", "d3"], status="superseded")}}
        out = await svc._directives_pass(state)
        assert out["generalized"] == 1 and len(calls) == 1


class TestDirectivesWindowRotation:
    """Window rotation fairness (2026-11-10 production evidence): build_clusters sorted by size descending (rule.py),
    fixed take-first max_per_window = forever only processing the largest cluster, small clusters starve permanently
    (o3 pure cluster 5+ consecutive rounds ranked 3rd with zero regeneration, 62-member giant sphere takes slot every round).
    Fix: state["directive_window_cursor"] cursor circular slice, each cluster ≤ ceil(n/w) rounds guaranteed evaluation.
    """

    # 3 clusters × 3 members: independent CJK words (4-gram zero intersection, no shared anchors across clusters), each across 2 sessions
    CLUSTERS = {
        "A": ("阿尔法链路巡检记录", ["s1", "s2", "s1"]),
        "B": ("量子存储池均衡策略", ["s3", "s4", "s3"]),
        "C": ("石墨缓存层淘汰方案", ["s5", "s6", "s5"]),
    }
    CANNED = '[{"rule": "当需要巡检时使用既定流程", "topic": "巡检流程", "member_indices": [1, 2, 3]}]'

    def _seed(self, service, monkeypatch, clusters=None):
        """N-cluster memories + intra-cluster mutual-knn search stub (cross-cluster zero neighbors)"""
        from agentstore.models import MemoryItem, SearchResult

        clusters = clusters or self.CLUSTERS
        base_of: dict[str, str] = {}  # member id -> cluster base string
        items = []
        for cid, (base, sessions) in clusters.items():
            for i, sid in enumerate(sessions, 1):
                mid = f"{cid}{i}"
                items.append(
                    MemoryItem(
                        id=mid,
                        memory=f"{base}{mid}",
                        user_id="default",
                        metadata={"type": "auto_capture", "session_id": sid, "scene": "/work/proj"},
                    )
                )
                base_of[mid] = base
        service._all_memories = items
        text2id = {m.memory: m.id for m in items}

        async def _search(query, user_id=None, top_k=10, filters=None, search_mode=None, bm25_k=1.5):
            if filters and any(f.get("type") == "rule" for f in filters.get("AND", [])):
                return SearchResult(results=[], total=0)  # Rule dedup: no existing rules
            qid = text2id.get(query, "")
            hits = [
                MemoryItem(id=m.id, memory=m.memory, user_id=m.user_id, score=0.9, metadata=m.metadata)
                for m in items
                if qid and m.id != qid and base_of[m.id] == base_of[qid]
            ]
            return SearchResult(results=hits, total=len(hits))

        monkeypatch.setattr(service, "search_memory", _search)

    @staticmethod
    def _cluster_of_prompt(prompt: str) -> str:
        for cid, (base, _s) in TestDirectivesWindowRotation.CLUSTERS.items():
            if base in prompt:
                return cid
        return "?"

    @pytest.mark.asyncio
    async def test_rotation_covers_all_clusters(self, env, monkeypatch):
        """3 clusters window=1: 3 rounds each evaluate 1 cluster with full coverage; 4th round rotates back to first cluster (idempotent skip)"""
        svc, service, storage = env
        self._seed(service, monkeypatch)
        svc._rules_cfg["max_per_window"] = 1
        calls = []
        monkeypatch.setattr(svc, "_call_llm", lambda p: calls.append(p) or self.CANNED)

        state: dict = {}
        evaluated: list[str] = []
        cursors = []
        for _round in range(3):
            out = await svc._directives_pass(state)
            assert out["generalized"] == 1
            cid = self._cluster_of_prompt(calls[-1])
            assert cid != "?"
            evaluated.append(cid)
            cursors.append(state["directive_window_cursor"])
        assert sorted(evaluated) == ["A", "B", "C"]  # 3 rounds full coverage (order irrelevant)
        assert cursors == [1, 2, 0]  # n=3,w=1: cursor advance sequence

        # 4th round rotates back to 1st round's cluster: raw fp known → idempotent skip, zero new LLM calls
        out4 = await svc._directives_pass(state)
        assert out4["generalized"] == 0
        assert len(calls) == 3
        assert any("idempotent" in s["reason"] for s in out4["skipped"])
        assert state["directive_window_cursor"] == 1

    @pytest.mark.asyncio
    async def test_cursor_wraps_on_shrink(self, env, monkeypatch):
        """Cursor out-of-bounds self-heal: preset cursor=5, n=3 → start=2 → after processing cursor=(2+1)%3=0"""
        svc, service, storage = env
        self._seed(service, monkeypatch)
        svc._rules_cfg["max_per_window"] = 1
        calls = []
        monkeypatch.setattr(svc, "_call_llm", lambda p: calls.append(p) or self.CANNED)

        state: dict = {"directive_window_cursor": 5}
        out = await svc._directives_pass(state)
        assert out["generalized"] == 1 and len(calls) == 1
        assert state["directive_window_cursor"] == 0

    @pytest.mark.asyncio
    async def test_noop_when_window_covers_all(self, env, monkeypatch):
        """n≤w behavior unchanged: 2 clusters window=2, both evaluated every round, cursor always 0"""
        svc, service, storage = env
        self._seed(service, monkeypatch, clusters=dict(list(self.CLUSTERS.items())[:2]))
        svc._rules_cfg["max_per_window"] = 2
        calls = []
        monkeypatch.setattr(svc, "_call_llm", lambda p: calls.append(p) or self.CANNED)

        state: dict = {}
        out1 = await svc._directives_pass(state)
        assert out1["generalized"] == 2 and len(calls) == 2
        assert state["directive_window_cursor"] == 0
        # 2nd round: both clusters idempotent skip (raw fp in alias), still occupying slots, cursor unchanged
        out2 = await svc._directives_pass(state)
        assert out2["generalized"] == 0 and len(calls) == 2
        assert len(out2["skipped"]) == 2
        assert state["directive_window_cursor"] == 0


class TestEpisodeCounterGate:
    """Episode counter gate (2026-12-01): rules gate reads the maintained per-device counter
    instead of scanning the pool every round; recount initializes/corrects via count_rows."""

    @pytest.fixture(autouse=True)
    def _isolate_other_passes(self, monkeypatch):
        """Isolate the directives pass so get_all_calls assertions measure only the rules
        gate counter behavior (post-F1 the directives pass is itself counter-gated and
        never fetches unconditionally; the fake below also skips its clustering work)."""

        async def fake_directives_pass(self_svc, state, memories=None):
            return {"ran": False, "reason": "isolated in counter-gate tests"}

        monkeypatch.setattr(ConsolidationService, "_directives_pass", fake_directives_pass)

    async def _write_state(self, storage, state):
        await storage.store("consolidation/state.json", json.dumps(state), overwrite=True)

    @pytest.mark.asyncio
    async def test_gate_uses_counter_zero_fetch_when_insufficient(self, env):
        svc, service, storage = env
        dev = svc._device_id
        await self._write_state(
            storage,
            {
                "sessions": {},
                "totals": {"runs": 0, "episodes": 0},
                "ep_count_by_device": {dev: 10},
                "rules_episode_count": 8,
                "last_ep_recount": time.time(),
            },
        )
        out = await svc.consolidate_batch(force=True)
        assert out["rules"]["ran"] is False and "insufficient" in out["rules"]["reason"]
        assert service.get_all_calls == 0  # no full pool scan when the gate fails
        state = await svc._load_state()
        assert state["rules_episode_count"] == 8  # no pass -> baseline unchanged (advances only on executed pass)
        assert state["ep_count_by_device"] == {dev: 10}

    @pytest.mark.asyncio
    async def test_gate_passes_and_fetches_only_when_threshold_met(self, env, monkeypatch):
        svc, service, storage = env
        dev = svc._device_id
        await self._write_state(
            storage,
            {
                "sessions": {},
                "totals": {"runs": 0, "episodes": 0},
                "ep_count_by_device": {dev: 11},
                "rules_episode_count": 8,
                "last_ep_recount": time.time(),
            },
        )
        calls = []

        async def fake_rules_pass(state, max_window=None, memories=None):
            calls.append({"max_window": max_window, "memories": memories})
            return {"ran": True, "generalized": 0}

        monkeypatch.setattr(svc, "_rules_pass", fake_rules_pass)
        out = await svc.consolidate_batch(force=True)
        assert out["rules"]["ran"] is True
        assert len(calls) == 1  # gate passed: est 11 - prev 8 >= min_cluster 3
        assert service.get_all_calls == 1  # full fetch only when the gate passes
        assert calls[0]["max_window"] is None and calls[0]["memories"] is not None
        state = await svc._load_state()
        assert state["rules_episode_count"] == 11  # baseline advanced on executed pass

    @pytest.mark.asyncio
    async def test_recount_initializes_old_state_without_counter(self, env):
        svc, service, storage = env
        dev = svc._device_id
        service._ep_count = 7
        await self._write_state(
            storage, {"sessions": {}, "totals": {"runs": 0, "episodes": 0}, "rules_episode_count": 5}
        )
        out = await svc.consolidate_batch(force=True)
        assert out["rules"]["ran"] is False and "insufficient" in out["rules"]["reason"]
        state = await svc._load_state()
        assert state["ep_count_by_device"] == {dev: 7}
        assert state["last_ep_recount"] > 0
        assert state["rules_episode_count"] == 5  # est 7 - prev 5 = 2 < min_cluster: baseline unchanged
        assert service.get_all_calls == 0  # recount path never does a full scan

    @pytest.mark.asyncio
    async def test_pending_delta_folded_into_bucket_and_persisted(self, env):
        svc, service, storage = env
        dev = svc._device_id
        await self._write_state(
            storage,
            {
                "sessions": {},
                "totals": {"runs": 0, "episodes": 0},
                "ep_count_by_device": {dev: 10},
                "rules_episode_count": 8,
                "last_ep_recount": time.time(),
            },
        )
        svc._accumulate_ep_delta(-2)  # two episode deletions via MemoryService hook
        out = await svc.consolidate_batch(force=True)
        assert out["rules"]["ran"] is False and "insufficient" in out["rules"]["reason"]
        assert svc._pending_ep_delta == 0
        state = await svc._load_state()
        assert state["ep_count_by_device"] == {dev: 8}  # fold persisted
        assert state["rules_episode_count"] == 8
        assert service.get_all_calls == 0

    @pytest.mark.asyncio
    async def test_recount_corrects_drift_and_drops_stale_pending(self, env):
        svc, service, storage = env
        dev = svc._device_id
        service._ep_count = 12
        await self._write_state(
            storage,
            {
                "sessions": {},
                "totals": {"runs": 0, "episodes": 0},
                "ep_count_by_device": {dev: 5, "other-dev": 3},
                "rules_episode_count": 8,
                "last_ep_recount": 0,  # recount overdue
            },
        )
        svc._accumulate_ep_delta(-1)  # pre-recount deletion: already reflected in recount T
        out = await svc.consolidate_batch(force=True)
        assert out["rules"]["ran"] is False and "insufficient" in out["rules"]["reason"]
        assert svc._pending_ep_delta == 0  # dropped: subsumed by the recount snapshot
        state = await svc._load_state()
        assert state["ep_count_by_device"] == {dev: 9, "other-dev": 3}  # own = T(12) - others(3)
        # Gate passed (12-8>=3) but the real rules pass declined the empty pool -> baseline
        # stays at 8 for next-round retry
        assert state["rules_episode_count"] == 8
        assert state["last_ep_recount"] > 0

    @pytest.mark.asyncio
    async def test_created_increment_from_episodes_phase(self, env, monkeypatch):
        svc, service, storage = env
        dev = svc._device_id
        await self._write_state(
            storage,
            {
                "sessions": {},
                "totals": {"runs": 0, "episodes": 0},
                "ep_count_by_device": {dev: 5},
                "rules_episode_count": 8,
                "last_ep_recount": time.time(),
            },
        )
        await _seed(storage, "ses_a")

        async def fake_consolidate_one(sid, updated, state):
            return {"session_id": sid, "status": "done", "episodes": 3, "chunks": 1}

        monkeypatch.setattr(svc, "_consolidate_one", fake_consolidate_one)
        out = await svc.consolidate_batch(force=True)
        assert out["ran"] is True and out["episodes"] == 3
        state = await svc._load_state()
        assert state["ep_count_by_device"] == {dev: 8}  # 5 + created(3)
        assert state["totals"]["episodes"] == 3
        assert service.get_all_calls == 0  # est 8 - prev 8 = 0 < min_cluster: no fetch


class TestAutoCaptureCounterGate:
    """Auto-capture counter gate (F1, 2026-12-03): directives gate mirrors the episode
    counter gate -- a maintained per-device counter replaces the per-round unconditional
    full-pool fetch; recount initializes/corrects via count_rows pushdown."""

    @pytest.fixture(autouse=True)
    def _isolate_rules_pass(self, monkeypatch):
        async def fake_rules_pass(self_svc, state, max_window=None, memories=None):
            return {"ran": False, "reason": "isolated in ac-gate tests"}

        monkeypatch.setattr(ConsolidationService, "_rules_pass", fake_rules_pass)

    async def _write_state(self, storage, state):
        await storage.store("consolidation/state.json", json.dumps(state), overwrite=True)

    @pytest.mark.asyncio
    async def test_gate_zero_fetch_when_insufficient(self, env):
        svc, service, storage = env
        dev = svc._device_id
        await self._write_state(
            storage,
            {
                "sessions": {},
                "totals": {"runs": 0, "episodes": 0},
                "ac_count_by_device": {dev: 2},
                "directives_ac_count": 0,
                "last_ac_recount": time.time(),
            },
        )
        out = await svc.consolidate_batch(force=True)
        assert out["directives"]["ran"] is False and "insufficient" in out["directives"]["reason"]
        assert service.get_all_calls == 0  # no full pool scan when the gate fails
        state = await svc._load_state()
        assert state["directives_ac_count"] == 0  # no pass -> baseline unchanged
        assert state["ac_count_by_device"] == {dev: 2}

    @pytest.mark.asyncio
    async def test_gate_passes_and_baseline_advances_on_ran(self, env, monkeypatch):
        svc, service, storage = env
        dev = svc._device_id
        await self._write_state(
            storage,
            {
                "sessions": {},
                "totals": {"runs": 0, "episodes": 0},
                "ac_count_by_device": {dev: 5},
                "directives_ac_count": 0,
                "last_ac_recount": time.time(),
            },
        )
        calls = []

        async def fake_directives_pass(state, memories=None):
            calls.append({"memories": memories})
            return {"ran": True, "generalized": 0}

        monkeypatch.setattr(svc, "_directives_pass", fake_directives_pass)
        out = await svc.consolidate_batch(force=True)
        assert out["directives"]["ran"] is True
        assert len(calls) == 1  # gate passed: est 5 - prev 0 >= min_cluster 3
        assert service.get_all_calls == 1  # full fetch only when the gate passes
        assert calls[0]["memories"] is not None  # pre-fetched pool handed to the pass
        state = await svc._load_state()
        assert state["directives_ac_count"] == 5  # baseline advanced on executed pass

    @pytest.mark.asyncio
    async def test_declined_pass_keeps_baseline(self, env, monkeypatch):
        svc, service, storage = env
        dev = svc._device_id
        await self._write_state(
            storage,
            {
                "sessions": {},
                "totals": {"runs": 0, "episodes": 0},
                "ac_count_by_device": {dev: 4},
                "directives_ac_count": 1,
                "last_ac_recount": time.time(),
            },
        )

        async def fake_directives_pass(state, memories=None):
            return {"ran": False, "reason": "declined (lock contention)"}

        monkeypatch.setattr(svc, "_directives_pass", fake_directives_pass)
        out = await svc.consolidate_batch(force=True)
        assert out["directives"]["ran"] is False
        state = await svc._load_state()
        assert state["directives_ac_count"] == 1  # declined pass must not advance baseline

    @pytest.mark.asyncio
    async def test_recount_initializes_old_state_without_counter(self, env):
        svc, service, storage = env
        dev = svc._device_id
        service._ac_count = 2
        await self._write_state(
            storage, {"sessions": {}, "totals": {"runs": 0, "episodes": 0}, "directives_ac_count": 0}
        )
        out = await svc.consolidate_batch(force=True)
        assert out["directives"]["ran"] is False and "insufficient" in out["directives"]["reason"]
        state = await svc._load_state()
        assert state["ac_count_by_device"] == {dev: 2}
        assert state["last_ac_recount"] > 0
        assert service.get_all_calls == 0  # recount path never does a full scan

    @pytest.mark.asyncio
    async def test_pending_delta_folded_into_bucket_and_persisted(self, env):
        svc, service, storage = env
        dev = svc._device_id
        await self._write_state(
            storage,
            {
                "sessions": {},
                "totals": {"runs": 0, "episodes": 0},
                "ac_count_by_device": {dev: 5},
                "directives_ac_count": 5,
                "last_ac_recount": time.time(),
            },
        )
        svc._accumulate_ac_delta(-2)  # two auto_capture deletions via MemoryService hook
        out = await svc.consolidate_batch(force=True)
        assert out["directives"]["ran"] is False and "insufficient" in out["directives"]["reason"]
        assert svc._pending_ac_delta == 0
        state = await svc._load_state()
        assert state["ac_count_by_device"] == {dev: 3}  # fold persisted
        assert service.get_all_calls == 0

    @pytest.mark.asyncio
    async def test_increment_hook_reports_adds(self, env):
        # Positive deltas (plugin writes) accumulate in-process and open the gate next
        # round without any pool scan
        svc, service, storage = env
        svc._accumulate_ac_delta(3)
        assert svc._pending_ac_delta == 3


class TestTasksFingerprint:
    """Per-session fingerprint pre-check (F2, 2026-12-03): skip the distributed lock and
    todo fetch when the cursor state was already evaluated with no in_progress card."""

    async def _seed_cursor_only(self, storage, sid, updated):
        try:
            async with storage.open("sync/cursor.json") as f:
                cursor = json.loads(f.read().decode())
        except FileNotFoundError:
            cursor = {}
        cursor[sid] = {"updated": updated, "messages": 2, "synced_at": 1.0}
        await storage.store("sync/cursor.json", json.dumps(cursor), overwrite=True)

    def _lock_counter(self, svc, monkeypatch):
        calls = []

        async def counting_lock(sid):
            calls.append(sid)
            return True

        monkeypatch.setattr(svc, "_try_lock", counting_lock)
        return calls

    @pytest.mark.asyncio
    async def test_fingerprint_hit_skips_lock(self, env, monkeypatch):
        svc, service, storage = env
        upd = 1_700_000_000_000
        await self._seed_cursor_only(storage, "ses_fp", updated=upd)
        locks = self._lock_counter(svc, monkeypatch)
        state = {"tasks": {"ses_fp": {"status": "no_todo", "cursor_updated": upd}}}
        out = await svc._tasks_pass(state)
        assert locks == []  # fingerprint hit: no lock cycle at all
        assert any(s["reason"] == "unchanged since last check" for s in out["skipped"])

    @pytest.mark.asyncio
    async def test_cursor_bump_reevaluates(self, env, monkeypatch):
        svc, service, storage = env
        upd = 1_700_000_000_000
        await self._seed_cursor_only(storage, "ses_fp", updated=upd)
        locks = self._lock_counter(svc, monkeypatch)
        state = {"tasks": {"ses_fp": {"status": "no_todo", "cursor_updated": upd - 1}}}
        await svc._tasks_pass(state)
        assert locks == ["ses_fp"]  # stale fingerprint -> lock + re-evaluate
        assert state["tasks"]["ses_fp"]["cursor_updated"] == upd  # marker refreshed

    @pytest.mark.asyncio
    async def test_in_progress_card_never_skipped(self, env, monkeypatch):
        svc, service, storage = env
        upd = int(time.time() * 1000)  # active session: step skips at the activity check
        await self._seed_cursor_only(storage, "ses_fp", updated=upd)
        await storage.store(
            "sessions/default/ses_fp/todo.json",
            json.dumps([{"status": "pending", "content": "pending item"}]),
            overwrite=True,
        )
        locks = self._lock_counter(svc, monkeypatch)
        state = {"tasks": {"ses_fp": {"status": "in_progress", "cursor_updated": upd, "task_id": "tid"}}}
        out = await svc._tasks_pass(state)
        assert locks == ["ses_fp"]  # in_progress fingerprint must not skip
        assert any(s["reason"] == "session still active" for s in out["skipped"])
        assert state["tasks"]["ses_fp"]["status"] == "in_progress"  # active skip writes nothing

    @pytest.mark.asyncio
    async def test_no_todo_records_marker(self, env, monkeypatch):
        svc, service, storage = env
        upd = 1_700_000_000_000
        await self._seed_cursor_only(storage, "ses_fp", updated=upd)
        locks = self._lock_counter(svc, monkeypatch)
        state = {"tasks": {}}
        await svc._tasks_pass(state)
        assert locks == ["ses_fp"]
        rec = state["tasks"]["ses_fp"]
        assert rec["status"] == "no_todo" and rec["cursor_updated"] == upd
        # second round with identical cursor: fingerprint hit, zero locks
        locks.clear()
        await svc._tasks_pass(state)
        assert locks == []

    @pytest.mark.asyncio
    async def test_completion_records_fingerprint_without_prior_rec(self, env, monkeypatch):
        svc, service, storage = env
        upd = 1_700_000_000_000
        await self._seed_cursor_only(storage, "ses_fp", updated=upd)
        await storage.store(
            "sessions/default/ses_fp/todo.json",
            json.dumps([{"status": "completed", "content": "done item"}]),
            overwrite=True,
        )
        state = {"tasks": {}}
        out = await svc._tasks_pass(state)
        assert out["completed"] == 0  # no card existed
        rec = state["tasks"]["ses_fp"]
        assert rec["status"] == "done" and rec["cursor_updated"] == upd

    @pytest.mark.asyncio
    async def test_delete_failure_leaves_no_marker(self, env, monkeypatch):
        svc, service, storage = env
        upd = 1_700_000_000_000
        await self._seed_cursor_only(storage, "ses_fp", updated=upd)
        await storage.store(
            "sessions/default/ses_fp/todo.json",
            json.dumps([{"status": "completed", "content": "done item"}]),
            overwrite=True,
        )

        async def failing_delete(memory_id):
            raise RuntimeError("backend down")

        monkeypatch.setattr(service, "delete_memory", failing_delete)
        state = {"tasks": {"ses_fp": {"status": "in_progress", "task_id": "tid-1", "cursor_updated": upd - 1}}}
        with pytest.raises(RuntimeError):
            await svc._tasks_pass(state)
        assert state["tasks"]["ses_fp"].get("cursor_updated") == upd - 1  # failure -> marker untouched

    @pytest.mark.asyncio
    async def test_active_session_does_not_record(self, env, monkeypatch):
        svc, service, storage = env
        upd = int(time.time() * 1000)
        await self._seed_cursor_only(storage, "ses_fp", updated=upd)
        await storage.store(
            "sessions/default/ses_fp/todo.json",
            json.dumps([{"status": "pending", "content": "pending item"}]),
            overwrite=True,
        )
        state = {"tasks": {}}
        out = await svc._tasks_pass(state)
        assert any(s["reason"] == "session still active" for s in out["skipped"])
        assert "ses_fp" not in state["tasks"]  # time-variant outcome: no fingerprint


class TestIdleBackoff:
    """Idle backoff (F3, 2026-12-03): consecutive no-work rounds stretch the sleep
    interval exponentially (capped); activity changes reset at loop level."""

    def test_effective_sleep_growth_and_cap(self):
        assert ConsolidationService._effective_sleep(60, 0, 600) == 60
        assert ConsolidationService._effective_sleep(60, 1, 600) == 120
        assert ConsolidationService._effective_sleep(60, 2, 600) == 240
        assert ConsolidationService._effective_sleep(60, 4, 600) == 600  # capped
        assert ConsolidationService._effective_sleep(60, 10, 600) == 600  # exponent clamped

    @pytest.mark.asyncio
    async def test_streak_grows_on_empty_rounds(self, env, monkeypatch):
        svc, service, storage = env
        svc._idle_seconds = 0  # rounds always fire
        sleep_streaks = []

        def fake_sleep(interval, streak, cap):
            sleep_streaks.append(streak)
            return 0

        monkeypatch.setattr(svc, "_effective_sleep", fake_sleep)
        monkeypatch.setattr(type(svc), "_effective_sleep", staticmethod(fake_sleep))

        async def fake_activity():
            return 1000.0  # constant: no activity change ever

        monkeypatch.setattr(svc, "_last_activity_ts", fake_activity)
        rounds = []

        async def fake_batch(force=False, trigger="auto"):
            rounds.append(1)
            if len(rounds) >= 5:
                svc._stop.set()
            return {"ran": False}

        monkeypatch.setattr(svc, "consolidate_batch", fake_batch)
        await svc._run_loop()
        assert sleep_streaks[:4] == [1, 2, 3, 4]  # exponential streak growth

    @pytest.mark.asyncio
    async def test_s3_pause_does_not_grow_backoff_streak(self, env, monkeypatch):
        svc, service, storage = env
        svc._idle_seconds = 0
        sleep_streaks = []

        def fake_sleep(interval, streak, cap):
            sleep_streaks.append(streak)
            return 0

        monkeypatch.setattr(type(svc), "_effective_sleep", staticmethod(fake_sleep))

        async def fake_activity():
            return 1000.0

        monkeypatch.setattr(svc, "_last_activity_ts", fake_activity)
        rounds = []

        async def fake_batch(force=False, trigger="auto"):
            rounds.append(1)
            if len(rounds) >= 4:
                svc._stop.set()
            return {"ran": False, "reason": "s3_budget_exceeded", "s3_budget_exceeded": True}

        monkeypatch.setattr(svc, "consolidate_batch", fake_batch)
        await svc._run_loop()
        assert sleep_streaks == [0, 0, 0, 0]

    @pytest.mark.asyncio
    async def test_s3_pause_skips_activity_reads_and_batch(self, env, monkeypatch):
        svc, service, storage = env
        svc._idle_seconds = 0

        class Usage:
            def s3_exceeded(self):
                return True

        svc._usage = Usage()
        sleep_streaks = []

        def fake_sleep(interval, streak, cap):
            sleep_streaks.append(streak)
            svc._stop.set()
            return 0

        monkeypatch.setattr(type(svc), "_effective_sleep", staticmethod(fake_sleep))

        async def bad_activity():
            raise AssertionError("must not read sync cursors while S3-paused")

        async def bad_batch(force=False, trigger="auto"):
            raise AssertionError("must not enter consolidation round while S3-paused")

        monkeypatch.setattr(svc, "_last_activity_ts", bad_activity)
        monkeypatch.setattr(svc, "consolidate_batch", bad_batch)
        await svc._run_loop()
        assert sleep_streaks == [0]

    @pytest.mark.asyncio
    async def test_streak_resets_on_activity_change(self, env, monkeypatch):
        svc, service, storage = env
        svc._idle_seconds = 0
        sleep_streaks = []

        def fake_sleep(interval, streak, cap):
            sleep_streaks.append(streak)
            return 0

        monkeypatch.setattr(type(svc), "_effective_sleep", staticmethod(fake_sleep))
        activity_calls = []

        async def fake_activity():
            activity_calls.append(1)
            return float(len(activity_calls))  # advances every call

        monkeypatch.setattr(svc, "_last_activity_ts", fake_activity)
        rounds = []

        async def fake_batch(force=False, trigger="auto"):
            rounds.append(1)
            if len(rounds) >= 5:
                svc._stop.set()
            return {"ran": False}

        monkeypatch.setattr(svc, "consolidate_batch", fake_batch)
        await svc._run_loop()
        assert sleep_streaks == [1, 1, 1, 1, 1]  # reset before each round caps streak at 1


class TestIdleRoundOpsGuard:
    """Global false-green guard (2026-12-03): an idle round with all gates closed and
    all sessions fingerprinted must produce zero pool fetches and zero lock cycles --
    the end-to-end assertion that the fix actually shrinks per-round S3 ops."""

    @pytest.mark.asyncio
    async def test_idle_round_zero_fetch_zero_locks(self, env, monkeypatch):
        svc, service, storage = env
        dev = svc._device_id
        upd = 1_700_000_000_000
        await _seed(storage, "ses_a", updated=upd)
        locks = []

        async def counting_lock(sid):
            locks.append(sid)
            return True

        monkeypatch.setattr(svc, "_try_lock", counting_lock)
        await storage.store(
            "consolidation/state.json",
            json.dumps(
                {
                    "sessions": {"ses_a": {"updated": upd, "prompt_version": PROMPT_VERSION, "status": "done"}},
                    "totals": {"runs": 0, "episodes": 0},
                    "tasks": {"ses_a": {"status": "no_todo", "cursor_updated": upd}},
                    "ep_count_by_device": {dev: 0},
                    "rules_episode_count": 0,
                    "last_ep_recount": time.time(),
                    "ac_count_by_device": {dev: 0},
                    "directives_ac_count": 0,
                    "last_ac_recount": time.time(),
                }
            ),
            overwrite=True,
        )
        out = await svc.consolidate_batch(force=True)
        assert service.get_all_calls == 0  # rules + directives gates: no pool fetch
        assert locks == []  # tasks fingerprint: no lock churn
        assert out["directives"]["ran"] is False
        assert out["tasks"]["snapshotted"] == 0
        assert out["ran"] is False
