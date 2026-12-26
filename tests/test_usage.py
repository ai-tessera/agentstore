"""Token usage accounting & budget enforcement tests (F14, all-deterministic fakes, no network)

Covers: UsageService record/guard/summary (memory-only), persistence flush with device-authoritative
CAS merge + retention prune + collision retry, mem0 LLM instrumentation (pre-call gate + post-call
record + scope attribution + double-wrap idempotence), consolidation round budget skip/mid-round abort,
add_messages budget fallback (raw session preserved, zero data loss).
"""

import json
import os

import pytest

from agentstore.consolidation_service import ConsolidationService
from agentstore.llm_client import AgentStoreConfig
from agentstore.storage.factory import get_file_storage
from agentstore.usage import (
    BudgetExceeded,
    LLMRateLimitExceeded,
    S3BudgetExceeded,
    UsageService,
    current_scope,
    current_session_id,
    instrument_mem0_llm,
)

CONFIG = os.path.join(os.path.dirname(__file__), "test_config.yaml")


class FakeStorage:
    """In-memory storage with the CAS primitives UsageService uses."""

    def __init__(self):
        self.objects: dict[str, str] = {}
        self.etags: dict[str, int] = {}
        self.collide_once = False

    async def read_with_etag(self, key: str):
        if key not in self.objects:
            raise FileNotFoundError(key)
        return self.objects[key], f"etag-{self.etags[key]}"

    async def put_if_match(self, key: str, content: str, etag: str) -> tuple[bool, str]:
        if self.collide_once:
            self.collide_once = False
            return False, etag
        cur = self.etags.get(key)
        if key in self.objects and f"etag-{cur}" != etag:
            return False, f"etag-{cur}"
        self.etags[key] = self.etags.get(key, 0) + 1
        self.objects[key] = content
        return True, f"etag-{self.etags[key]}"

    async def put_if_absent(self, key: str, content: str) -> bool:
        if key in self.objects:
            return False
        self.etags[key] = 1
        self.objects[key] = content
        return True


class TestUsageCore:
    def test_record_and_summary_by_scope(self):
        u = UsageService(storage=None, daily_limit=0, device_id="dev-x")
        u.record("episodes", 100, 20)
        u.record("episodes", 50, 10)
        u.record("tags", 30, 5)
        s = u.summary()
        assert s["totals"] == {"prompt": 180, "completion": 35, "total": 215}
        assert s["by_scope"]["episodes"]["total"] == 180
        assert s["by_scope"]["tags"]["total"] == 35
        assert s["limit"] == 0 and s["exceeded"] is False
        assert s["days"][0]["total"] == 215

    def test_zero_usage_noop(self):
        u = UsageService(storage=None, daily_limit=10, device_id="d")
        u.record("episodes", 0, 0)
        assert u.today_total() == 0

    def test_budget_gate(self):
        u = UsageService(storage=None, daily_limit=100, device_id="d")
        u.record("episodes", 60, 30)
        assert not u.exceeded()
        u.guard()  # 90 < 100: no raise
        u.record("tags", 10, 5)  # 105 >= 100
        assert u.exceeded()
        with pytest.raises(BudgetExceeded):
            u.guard()

    def test_unlimited_never_exceeded(self):
        u = UsageService(storage=None, daily_limit=0, device_id="d")
        u.record("episodes", 10**9, 10**9)
        assert not u.exceeded()
        u.guard()


class TestLLMRateLimit:
    def test_global_calls_per_minute_window(self):
        clock = [100.0]
        u = UsageService(storage=None, daily_limit=0, device_id="d", llm_calls_per_minute_limit=2)
        u._clock = lambda: clock[0]
        u.guard()
        u.guard()
        with pytest.raises(LLMRateLimitExceeded):
            u.guard()
        assert u.rate_limit_status()["llm_calls_per_minute"] == {"limit": 2, "used": 2}
        clock[0] += 60.0
        u.guard()
        assert u.rate_limit_status()["llm_calls_per_minute"]["used"] == 1

    def test_per_session_calls_per_minute_window(self):
        u = UsageService(
            storage=None,
            daily_limit=0,
            device_id="d",
            llm_calls_per_minute_limit=0,
            llm_calls_per_session_per_minute_limit=2,
        )
        token_a = current_session_id.set("ses-a")
        try:
            u.guard()
            u.guard()
            with pytest.raises(LLMRateLimitExceeded):
                u.guard()
            token_b = current_session_id.set("ses-b")
            try:
                u.guard()
                u.guard()
                with pytest.raises(LLMRateLimitExceeded):
                    u.guard()
            finally:
                current_session_id.reset(token_b)
        finally:
            current_session_id.reset(token_a)
        # No session context: per-session limiter does not apply (global is disabled here)
        u.guard()
        u.guard()
        u.guard()

    def test_rate_limit_pre_call_blocks_provider(self):
        calls = []
        u = UsageService(storage=None, daily_limit=0, device_id="d", llm_calls_per_minute_limit=1)
        llm = _FakeMem0Llm(calls)
        instrument_mem0_llm(llm, u)
        llm.client.chat.completions.create()
        with pytest.raises(LLMRateLimitExceeded):
            llm.client.chat.completions.create()
        assert len(calls) == 1


class TestUsagePersistence:
    @pytest.mark.asyncio
    async def test_flush_merges_device_authoritative(self):
        storage = FakeStorage()
        # Pre-existing remote state: another device + stale entry for our device
        storage.objects["usage/state.json"] = json.dumps(
            {
                "days": {
                    "2099-01-01": {
                        "devices": {
                            "other-dev": {"mem0_infer": {"prompt": 7, "completion": 3}},
                            "dev-a": {"episodes": {"prompt": 1, "completion": 1}},
                        }
                    },
                    "2000-01-01": {"devices": {"other-dev": {"x": {"prompt": 9, "completion": 9}}}},
                }
            }
        )
        storage.etags["usage/state.json"] = 5
        u = UsageService(storage=storage, daily_limit=0, device_id="dev-a")
        await u.load()
        # Our device's stale remote entry must NOT double-count into today's merged view
        u.record("episodes", 100, 50)
        await u.flush()
        remote = json.loads(storage.objects["usage/state.json"])
        # stale day pruned by 31-day retention; our device counters accumulated authoritatively
        assert "2000-01-01" not in remote["days"]
        today = [d for d in remote["days"] if d != "2099-01-01"]
        assert len(today) == 1
        dev = remote["days"][today[0]]["devices"]["dev-a"]
        assert dev["episodes"] == {"prompt": 100, "completion": 50}
        # Other device's history untouched
        assert remote["days"]["2099-01-01"]["devices"]["other-dev"]["mem0_infer"]["prompt"] == 7
        # Summary today = pending(local) merged; other devices' past days stay in history
        s = u.summary()
        assert s["totals"]["total"] == 150

    @pytest.mark.asyncio
    async def test_flush_collision_retries_and_recovers(self):
        storage = FakeStorage()
        u = UsageService(storage=storage, daily_limit=0, device_id="d1")
        u.record("tags", 10, 2)
        storage.collide_once = True
        await u.flush()
        remote = json.loads(storage.objects["usage/state.json"])
        today = list(remote["days"].keys())[0]
        assert remote["days"][today]["devices"]["d1"]["tags"] == {"prompt": 10, "completion": 2}

    @pytest.mark.asyncio
    async def test_flush_failure_requeues(self):
        class BoomStorage(FakeStorage):
            async def read_with_etag(self, key):
                raise RuntimeError("S3 down")

        u = UsageService(storage=BoomStorage(), daily_limit=0, device_id="d1")
        u.record("episodes", 5, 5)
        await u.flush()  # must not raise
        assert u.today_total() == 10  # delta re-queued

    @pytest.mark.asyncio
    async def test_flush_three_consecutive_collisions_requeues_then_recovers(self):
        """Multi-device heavy contention: 3 CAS collisions in one flush must NOT drop the
        delta — it is re-queued and lands on a later flush (regression: previously the
        merge exhausted retries with a normal return and the swapped-out delta was lost)."""

        class ContendedStorage(FakeStorage):
            def __init__(self):
                super().__init__()
                self.always_collide = True

            async def put_if_match(self, key, content, etag):
                if self.always_collide:
                    return False, etag  # simulate another device winning every race
                return await super().put_if_match(key, content, etag)

        storage = ContendedStorage()
        storage.objects["usage/state.json"] = json.dumps({"days": {}})  # existing file → put_if_match path
        storage.etags["usage/state.json"] = 1
        u = UsageService(storage=storage, daily_limit=0, device_id="d1")
        await u.load()
        u.record("episodes", 10, 4)
        await u.flush()  # 3 collisions → raise internally → re-queued, no exception escapes
        assert u.today_total() == 14  # still counted via pending
        assert "usage/state.json" in storage.objects  # remote untouched
        assert json.loads(storage.objects["usage/state.json"])["days"] == {}  # nothing half-written
        # Contention clears → next flush lands the full delta
        storage.always_collide = False
        await u.flush()
        remote = json.loads(storage.objects["usage/state.json"])
        today = list(remote["days"].keys())[0]
        assert remote["days"][today]["devices"]["d1"]["episodes"] == {"prompt": 10, "completion": 4}

    @pytest.mark.asyncio
    async def test_no_storage_memory_only(self):
        u = UsageService(storage=None, daily_limit=0, device_id="d1")
        u.record("episodes", 5, 5)
        await u.load()
        await u.flush()
        assert u.today_total() == 10


class _FakeUsage:
    """Minimal resp.usage stand-in."""

    def __init__(self, prompt=11, completion=4):
        self.prompt_tokens = prompt
        self.completion_tokens = completion


class _FakeCompletions:
    def __init__(self, calls):
        self._calls = calls

    def create(self, *args, **kwargs):
        self._calls.append(kwargs)

        class R:
            usage = _FakeUsage()

        return R()


class _FakeMem0Llm:
    def __init__(self, calls):
        class Chat:
            pass

        self.client = type("C", (), {})()
        self.client.chat = Chat()
        self.client.chat.completions = _FakeCompletions(calls)


class TestInstrumentMem0Llm:
    def test_record_and_scope_attribution(self):
        calls = []
        u = UsageService(storage=None, daily_limit=0, device_id="d")
        llm = _FakeMem0Llm(calls)
        assert instrument_mem0_llm(llm, u) is True
        llm.client.chat.completions.create(model="m", messages=[])
        assert u.summary()["by_scope"]["mem0_infer"]["total"] == 15
        token = current_scope.set("tags")
        try:
            llm.client.chat.completions.create(model="m", messages=[])
        finally:
            current_scope.reset(token)
        assert u.summary()["by_scope"]["tags"]["total"] == 15
        assert len(calls) == 2

    def test_pre_call_budget_gate(self):
        calls = []
        u = UsageService(storage=None, daily_limit=1, device_id="d")
        llm = _FakeMem0Llm(calls)
        instrument_mem0_llm(llm, u)
        llm.client.chat.completions.create()  # 15 tokens > limit 1
        with pytest.raises(BudgetExceeded):
            llm.client.chat.completions.create()
        assert len(calls) == 1  # second call blocked BEFORE hitting the provider

    def test_double_wrap_idempotent(self):
        calls = []
        u = UsageService(storage=None, daily_limit=0, device_id="d")
        llm = _FakeMem0Llm(calls)
        instrument_mem0_llm(llm, u)
        assert instrument_mem0_llm(llm, u) is True
        llm.client.chat.completions.create()
        assert u.today_total() == 15  # recorded once, not twice


class _FakeMemory:
    def __init__(self):
        self.adds = []

    def add(self, **kwargs):
        self.adds.append(kwargs)
        return {"results": [{"id": f"m{len(self.adds)}"}]}


class _FakeService:
    def __init__(self, storage):
        self._storage = storage
        self._memory = _FakeMemory()
        self._canonical_user_id = "default"
        self._usage = None

    async def get_session_episodes(self, user_id, session_id):
        return []

    async def delete_memory(self, memory_id):
        pass

    async def get_all_memories(self, user_id):
        from agentstore.models import SearchResult

        return SearchResult(results=[], total=0)

    async def search_memory(self, query, user_id, top_k=10, filters=None, search_mode=None, bm25_k=1.5):
        from agentstore.models import SearchResult

        return SearchResult(results=[], total=0)


def _export(sid="ses_x"):
    return {
        "info": {"id": sid, "directory": "/work/proj", "time": {"updated": 1_700_000_000_000}},
        "messages": [{"info": {"role": "user"}, "parts": [{"type": "text", "text": "hello"}]}],
    }


async def _seed(storage, sid, updated=1_700_000_000_000):
    await storage.store(
        f"sessions/default/{sid}/export.json",
        json.dumps(_export(sid), ensure_ascii=False),
        overwrite=True,
    )
    try:
        async with storage.open("sync/cursor.json") as f:
            cursor = json.loads(f.read().decode())
    except FileNotFoundError:
        cursor = {}
    cursor[sid] = {"updated": updated, "messages": 1, "synced_at": 1.0}
    await storage.store("sync/cursor.json", json.dumps(cursor), overwrite=True)


GOOD_LLM = '[{"goal": "did a thing", "outcome": "success: it worked", "lesson": "check config first"}]'


@pytest.fixture
def env(tmp_path):
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    service = _FakeService(storage)
    config = AgentStoreConfig(CONFIG)
    svc = ConsolidationService(config, service)
    svc._idle_seconds = 600
    svc._batch_size = 2
    svc._delay = 0
    return svc, service, storage


class TestConsolidationBudget:
    @pytest.mark.asyncio
    async def test_round_skipped_when_budget_exceeded(self, env, monkeypatch):
        svc, service, storage = env
        usage = UsageService(storage=None, daily_limit=1, device_id="d")
        usage.record("episodes", 5, 5)  # already over limit
        service._usage = usage
        svc._usage = usage
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: (_ for _ in ()).throw(AssertionError("must not call LLM")))
        await _seed(storage, "ses_x")
        out = await svc.consolidate_batch(force=True)
        assert out["ran"] is False
        assert out["reason"] == "budget_exceeded"
        # Session stays pending (not marked done, no retry burned)
        st = await svc.status()
        assert st["pending"] == 1
        assert st["by_status"].get("retry", 0) == 0

    @pytest.mark.asyncio
    async def test_auto_round_skipped_when_s3_budget_exceeded(self, env):
        svc, service, storage = env
        from agentstore.usage import S3Metrics

        s3 = S3Metrics("d")
        s3.record("put", 1, "consolidation")
        usage = UsageService(
            storage=None,
            daily_limit=0,
            device_id="d",
            s3_metrics=s3,
            daily_s3_ops_limit=1,
            daily_s3_bytes_limit=0,
        )
        service._usage = usage
        svc._usage = usage
        svc._idle_seconds = -1  # idle gate must not mask the S3 gate
        await _seed(storage, "ses_x")
        out = await svc.consolidate_batch(force=False)
        assert out["ran"] is False
        assert out["reason"] == "s3_budget_exceeded"
        assert out["s3_budget_exceeded"] is True
        st = await svc.status()
        assert st["pending"] == 1
        assert st["s3_budget"]["exceeded"] is True

    @pytest.mark.asyncio
    async def test_auto_s3_skip_does_not_read_state(self, env, monkeypatch):
        svc, service, storage = env
        from agentstore.usage import S3Metrics

        s3 = S3Metrics("d")
        s3.record("put", 1, "consolidation")
        usage = UsageService(
            storage=None,
            daily_limit=0,
            device_id="d",
            s3_metrics=s3,
            daily_s3_ops_limit=1,
            daily_s3_bytes_limit=0,
        )
        service._usage = usage
        svc._usage = usage
        monkeypatch.setattr(svc, "_load_state", lambda: (_ for _ in ()).throw(AssertionError("must not load")))
        out = await svc.consolidate_batch(force=False)
        assert out["reason"] == "s3_budget_exceeded"

    @pytest.mark.asyncio
    async def test_manual_force_runs_when_s3_budget_exceeded(self, env, monkeypatch):
        svc, service, storage = env
        from agentstore.usage import S3Metrics

        s3 = S3Metrics("d")
        s3.record("put", 1, "consolidation")
        usage = UsageService(
            storage=None,
            daily_limit=0,
            device_id="d",
            s3_metrics=s3,
            daily_s3_ops_limit=1,
            daily_s3_bytes_limit=0,
        )
        service._usage = usage
        svc._usage = usage
        await _seed(storage, "ses_x")
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_LLM)
        out = await svc.consolidate_batch(force=True)
        assert out["ran"] is True
        assert out.get("s3_budget_exceeded") is not True
        st = await svc.status()
        assert st["pending"] == 0
        assert st["by_status"].get("done", 0) == 1

    @pytest.mark.asyncio
    async def test_mid_round_s3_abort_keeps_processed_and_pending(self, env, monkeypatch):
        svc, service, storage = env
        from agentstore.usage import S3Metrics

        s3 = S3Metrics("d")
        usage = UsageService(
            storage=None,
            daily_limit=0,
            device_id="d",
            s3_metrics=s3,
            daily_s3_ops_limit=1,
            daily_s3_bytes_limit=0,
        )
        service._usage = usage
        svc._usage = usage
        svc._idle_seconds = -1

        def llm(prompt):
            s3.record("put", 1, "consolidation")  # first session pushes us over the cap
            return GOOD_LLM

        monkeypatch.setattr(svc, "_call_llm", llm)
        for i in range(2):
            await _seed(storage, f"ses_{i}")
        out = await svc.consolidate_batch(force=False)
        assert out.get("s3_budget_exceeded") is True
        assert out["batch"] == 1
        st = await svc.status()
        assert st["pending"] == 1

    @pytest.mark.asyncio
    async def test_mid_round_abort_keeps_processed_and_pending(self, env, monkeypatch):
        svc, service, storage = env
        usage = UsageService(storage=None, daily_limit=100, device_id="d")
        service._usage = usage
        svc._usage = usage

        calls = {"n": 0}

        def llm(prompt):
            calls["n"] += 1
            if calls["n"] >= 2:
                # Simulate the real _call_llm path: budget gate trips on the 2nd session
                usage.record("episodes", 60, 50)  # 110 >= 100
                usage.guard()
            return GOOD_LLM

        monkeypatch.setattr(svc, "_call_llm", llm)
        for i in range(2):
            await _seed(storage, f"ses_{i}")
        out = await svc.consolidate_batch(force=True)
        assert out.get("budget_exceeded") is True
        assert out["batch"] == 1  # first session consolidated...
        st = await svc.status()
        assert st["pending"] == 1  # ...second stays pending for the next round

    @pytest.mark.asyncio
    async def test_call_llm_records_usage(self, env, monkeypatch):
        svc, service, _ = env
        usage = UsageService(storage=None, daily_limit=0, device_id="d")
        svc._usage = usage
        resp = type("R", (), {})()
        resp.usage = _FakeUsage(prompt=42, completion=7)
        resp.choices = [type("C", (), {"message": type("M", (), {"content": "{}"})()})()]
        client = type("X", (), {})()
        client.chat = type("Y", (), {})()
        client.chat.completions = type("Z", (), {"create": lambda self, **kw: resp})()
        monkeypatch.setattr(svc, "_get_llm", lambda: (client, "m", 100))
        current_scope.set("episodes")
        svc._call_llm("prompt")
        assert usage.summary()["by_scope"]["episodes"]["total"] == 49

    @pytest.mark.asyncio
    async def test_call_llm_guard_raises_budget_exceeded(self, env, monkeypatch):
        svc, _, _ = env
        usage = UsageService(storage=None, daily_limit=1, device_id="d")
        usage.record("episodes", 2, 2)
        svc._usage = usage
        monkeypatch.setattr(svc, "_get_llm", lambda: (_ for _ in ()).throw(AssertionError("must not build client")))
        with pytest.raises(BudgetExceeded):
            svc._call_llm("prompt")


class TestAddMessagesBudgetFallback:
    @pytest.mark.asyncio
    async def test_budget_exceeded_preserves_raw_session(self, tmp_path, monkeypatch):
        from agentstore.memory_service import MemoryService

        config = AgentStoreConfig(CONFIG)
        svc = MemoryService.__new__(MemoryService)
        svc._config = config
        svc._canonical_user_id = "default"
        svc._storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        svc._usage = UsageService(storage=None, daily_limit=1, device_id="d")
        svc._usage.record("episodes", 9, 9)

        class BoomMemory:
            def add(self, **kwargs):
                # Simulates the instrumented mem0 LLM raising BudgetExceeded pre-call
                raise BudgetExceeded("daily token budget reached")

        svc._memory = BoomMemory()
        out = await svc.add_messages(
            messages=[{"role": "user", "content": "important fact"}],
            user_id="default",
            session_id="ses_budget",
            infer=True,
        )
        assert out["memories_created"] == 0
        assert out["budget_exceeded"] is True
        # Raw session durably stored — consolidation can redrive later (zero data loss)
        assert out["session_path"]
        async with svc._storage.open(out["session_path"]) as f:
            saved = json.loads(f.read().decode("utf-8"))
        assert saved["messages"][0]["content"] == "important fact"

    @pytest.mark.asyncio
    async def test_add_messages_sets_current_session_id(self, tmp_path, monkeypatch):
        from agentstore.memory_service import MemoryService

        config = AgentStoreConfig(CONFIG)
        svc = MemoryService.__new__(MemoryService)
        svc._config = config
        svc._canonical_user_id = "default"
        svc._storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        svc._usage = UsageService(storage=None, daily_limit=0, device_id="d")
        seen = []

        class CaptureMemory:
            def add(self, **kwargs):
                seen.append(current_session_id.get())
                raise BudgetExceeded("stop before provider")

        svc._memory = CaptureMemory()
        before = current_session_id.get()
        out = await svc.add_messages(
            messages=[{"role": "user", "content": "session context fact"}],
            user_id="default",
            session_id="ses_ctx",
            infer=True,
        )
        assert out["budget_exceeded"] is True
        assert seen == ["ses_ctx"]
        assert current_session_id.get() == before


class TestS3Metrics:
    def test_record_increments_counters(self):
        from agentstore.usage import S3Metrics

        m = S3Metrics("dev-x")
        m.record("put", 100, "memory")
        m.record("put", 200, "memory")
        m.record("get", 50, "memory")
        m.record("del", 0, "memory")
        pending = m.swap_pending()
        today = list(pending.keys())[0]
        bo = pending[today]["by_op"]
        assert bo["put"] == {"count": 2, "bytes": 300}
        assert bo["get"] == {"count": 1, "bytes": 50}
        assert bo["del"] == {"count": 1, "bytes": 0}
        bs = pending[today]["by_scope"]
        assert bs["memory"]["put"]["count"] == 2

    def test_swap_and_requeue(self):
        from agentstore.usage import S3Metrics

        m = S3Metrics("dev-x")
        m.record("put", 100, "memory")
        pending = m.swap_pending()
        m.record("put", 50, "memory")
        m.re_queue(pending)
        pending2 = m.swap_pending()
        today = list(pending2.keys())[0]
        assert pending2[today]["by_op"]["put"] == {"count": 2, "bytes": 150}

    def test_merge_existing_remote(self):
        from agentstore.usage import S3Metrics

        remote = {
            "2026-01-01": {
                "other-dev": {"by_op": {"put": {"count": 5, "bytes": 500}}},
            },
        }
        pending = {"2026-01-01": {"by_op": {"put": {"count": 3, "bytes": 300}}}}
        merged = S3Metrics.merge(pending, remote, "dev-x")
        assert merged["2026-01-01"]["other-dev"]["by_op"]["put"]["count"] == 5
        assert merged["2026-01-01"]["dev-x"]["by_op"]["put"]["count"] == 3

    def test_merge_no_remote(self):
        from agentstore.usage import S3Metrics

        pending = {"2026-01-01": {"by_op": {"get": {"count": 1, "bytes": 100}}}}
        merged = S3Metrics.merge(pending, {}, "dev-x")
        assert merged["2026-01-01"]["dev-x"]["by_op"]["get"]["count"] == 1

    def test_summary_across_devices(self):
        from agentstore.usage import S3Metrics

        data = {
            "2026-01-01": {
                "dev-a": {
                    "by_op": {"put": {"count": 2, "bytes": 200}, "get": {"count": 3, "bytes": 300}},
                    "by_scope": {"memory": {"put": {"count": 2, "bytes": 200}, "get": {"count": 3, "bytes": 300}}},
                },
                "dev-b": {
                    "by_op": {"put": {"count": 1, "bytes": 100}},
                    "by_scope": {"consolidation": {"put": {"count": 1, "bytes": 100}}},
                },
            },
        }
        s = S3Metrics.summary(data, "2026-01-01", {"dev-a", "dev-b"})
        assert s["total_ops"] == 6
        assert s["total_bytes"] == 600
        assert s["by_op"]["put"]["count"] == 3
        assert s["by_op"]["get"]["count"] == 3
        assert s["by_scope"]["memory"]["count"] == 5
        assert s["by_scope"]["consolidation"]["count"] == 1

    def test_summary_empty_data(self):
        from agentstore.usage import S3Metrics

        assert S3Metrics.summary({}, "2099-01-01", set()) is None

    def test_invalid_op_ignored(self):
        from agentstore.usage import S3Metrics

        m = S3Metrics("dev-x")
        m.record("unknown_op", 999, "memory")
        pending = m.swap_pending()
        assert not pending


class TestS3UsageIntegration:
    def test_summary_includes_s3_when_s3_metrics_provided(self):
        from agentstore.usage import S3Metrics, UsageService, _today

        today = _today()
        s3 = S3Metrics("dev-x")
        u = UsageService(storage=None, daily_limit=0, device_id="dev-x", s3_metrics=s3)
        u._s3_remote = {
            today: {"dev-x": {"by_op": {"put": {"count": 5, "bytes": 500}}}},
        }
        s = u.summary()
        assert "s3" in s
        assert s["s3"]["total_ops"] == 5

    def test_summary_no_s3_when_no_s3_metrics(self):
        from agentstore.usage import UsageService

        u = UsageService(storage=None, daily_limit=0, device_id="dev-x")
        s = u.summary()
        assert "s3" not in s
        assert "s3_days" not in s
        assert "s3_budget" not in s

    def test_s3_budget_defaults_and_ops_limit(self):
        from agentstore.usage import S3Metrics, UsageService

        s3 = S3Metrics("dev-x")
        s3.record("put", 10, "sync")
        u = UsageService(
            storage=None,
            daily_limit=0,
            device_id="dev-x",
            s3_metrics=s3,
            daily_s3_ops_limit=1,
            daily_s3_bytes_limit=0,
        )
        b = u.s3_budget()
        assert b["limits"] == {"ops": 1, "bytes": 0}
        assert b["today"] == {"ops": 1, "bytes": 10}
        assert b["exceeded"] is True
        assert b["exceeded_dimensions"] == ["ops"]
        assert b["paused"] == ["session_backup", "consolidation_auto"]
        assert b["manual_override"] is True
        assert b["resets_at"].endswith("Z")
        with pytest.raises(S3BudgetExceeded):
            u.s3_guard()
        assert "s3_budget" in u.summary()

    def test_s3_budget_repeated_reads_do_not_double_count(self):
        from agentstore.usage import S3Metrics, UsageService, _today

        today = _today()
        s3 = S3Metrics("dev-x")
        s3.record("put", 10, "sync")
        u = UsageService(
            storage=None,
            daily_limit=0,
            device_id="dev-x",
            s3_metrics=s3,
            daily_s3_ops_limit=30000,
            daily_s3_bytes_limit=0,
        )
        u._s3_remote = {today: {"dev-x": {"by_op": {"put": {"count": 100, "bytes": 1000}}}}}
        first = u.s3_budget()
        second = u.s3_budget()
        assert first["today"] == second["today"] == {"ops": 101, "bytes": 1010}
        assert u._s3_remote[today]["dev-x"]["by_op"]["put"] == {"count": 100, "bytes": 1000}
        assert u.summary()["s3"]["total_ops"] == 101

    def test_s3_budget_aggregates_other_devices(self):
        from agentstore.usage import S3Metrics, UsageService, _today

        today = _today()
        s3 = S3Metrics("dev-x")
        s3.record("put", 10, "sync")
        u = UsageService(
            storage=None,
            daily_limit=0,
            device_id="dev-x",
            s3_metrics=s3,
            daily_s3_ops_limit=30000,
            daily_s3_bytes_limit=0,
        )
        u._s3_remote = {today: {"dev-y": {"by_op": {"get": {"count": 5, "bytes": 500}}}}}
        b = u.s3_budget()
        assert b["today"] == {"ops": 6, "bytes": 510}

    def test_s3_budget_utc_day_rollover(self, monkeypatch):
        import agentstore.usage as usage_mod
        from agentstore.usage import S3Metrics, UsageService, _today

        today = _today()
        s3 = S3Metrics("dev-x")
        u = UsageService(
            storage=None,
            daily_limit=0,
            device_id="dev-x",
            s3_metrics=s3,
            daily_s3_ops_limit=10,
            daily_s3_bytes_limit=0,
        )
        u._s3_remote = {today: {"dev-x": {"by_op": {"put": {"count": 10, "bytes": 0}}}}}
        assert u.s3_exceeded() is True
        monkeypatch.setattr(usage_mod, "_today", lambda: "2099-01-01")
        assert u.s3_budget()["today"] == {"ops": 0, "bytes": 0}
        assert u.s3_exceeded() is False

    def test_s3_budget_bytes_limit_and_unlimited(self):
        from agentstore.usage import S3Metrics, UsageService

        s3 = S3Metrics("dev-x")
        s3.record("get", 3 * 1024**3, "vectors")
        u = UsageService(
            storage=None,
            daily_limit=0,
            device_id="dev-x",
            s3_metrics=s3,
            daily_s3_ops_limit=0,
            daily_s3_bytes_limit=3 * 1024**3,
        )
        b = u.s3_budget()
        assert b["exceeded_dimensions"] == ["bytes"]
        assert u.s3_exceeded() is True

        unlimited = UsageService(
            storage=None,
            daily_limit=0,
            device_id="dev-x",
            s3_metrics=s3,
            daily_s3_ops_limit=0,
            daily_s3_bytes_limit=0,
        )
        assert unlimited.s3_exceeded() is False
        unlimited.s3_guard()  # no raise

    def test_summary_s3_days_history(self):
        """s3_days: today (live merged incl. pending) first, then past days newest-first,
        each aggregated across devices (2026-12-01 daily history feature)"""
        from agentstore.usage import S3Metrics, UsageService, _today

        today = _today()
        s3 = S3Metrics("dev-x")
        s3.record("put", 250, "memory")  # pending: 2 puts merged into today's live view
        s3.record("put", 250, "memory")
        u = UsageService(storage=None, daily_limit=0, device_id="dev-x", s3_metrics=s3)
        u._s3_remote = {
            today: {"dev-x": {"by_op": {"put": {"count": 5, "bytes": 500}}}},
            "2026-01-02": {
                "dev-x": {"by_op": {"get": {"count": 3, "bytes": 300}}},
                "dev-y": {"by_op": {"get": {"count": 4, "bytes": 400}}},
            },
            "2026-01-01": {"dev-y": {"by_op": {"put": {"count": 1, "bytes": 100}}}},
        }
        s = u.summary(days=7)
        days = s["s3_days"]
        assert [d["date"] for d in days] == [today, "2026-01-02", "2026-01-01"]
        assert days[0]["total_ops"] == 7  # 5 remote + 2 pending
        assert days[1]["by_op"]["get"]["count"] == 7  # cross-device aggregation
        assert days[1]["total_bytes"] == 700
        assert days[2]["total_ops"] == 1

    def test_summary_s3_days_respects_days_cap(self):
        from agentstore.usage import S3Metrics, UsageService, _today

        today = _today()
        s3 = S3Metrics("dev-x")
        u = UsageService(storage=None, daily_limit=0, device_id="dev-x", s3_metrics=s3)
        u._s3_remote = {
            today: {"dev-x": {"by_op": {"put": {"count": 5, "bytes": 500}}}},
            "2026-01-02": {"dev-x": {"by_op": {"get": {"count": 3, "bytes": 300}}}},
        }
        s = u.summary(days=1)
        assert [d["date"] for d in s["s3_days"]] == [today]

    @pytest.mark.asyncio
    async def test_flush_includes_s3_in_state_json(self):
        from agentstore.usage import S3Metrics, UsageService

        storage = FakeStorage()
        s3 = S3Metrics("dev-x")
        s3.record("put", 100, "memory")
        s3.record("get", 200, "memory")
        s3_pending = s3.swap_pending()
        u = UsageService(storage=storage, daily_limit=0, device_id="dev-x", s3_metrics=s3)
        u.record("episodes", 50, 25)
        await u._flush_merged(u._pending, s3_pending)
        remote = json.loads(storage.objects["usage/state.json"])
        assert "s3" in remote
        s3_day = list(remote["s3"].keys())[0]
        dev = remote["s3"][s3_day]["dev-x"]
        assert dev["by_op"]["put"]["count"] == 1
        assert dev["by_op"]["get"]["count"] == 1

    @pytest.mark.asyncio
    async def test_token_only_flush_preserves_remote_s3(self):
        from agentstore.usage import S3Metrics, UsageService, _today

        storage = FakeStorage()
        remote_s3 = {_today(): {"dev-y": {"by_op": {"get": {"count": 5, "bytes": 500}}}}}
        storage.objects["usage/state.json"] = json.dumps({"days": {}, "s3": remote_s3})
        storage.etags["usage/state.json"] = 1
        s3 = S3Metrics("dev-x")
        u = UsageService(storage=storage, daily_limit=0, device_id="dev-x", s3_metrics=s3)
        await u.load()
        u.record("episodes", 10, 5)
        await u.flush()
        remote = json.loads(storage.objects["usage/state.json"])
        assert remote["s3"] == remote_s3
        assert u._s3_remote == remote_s3
        assert u.s3_budget()["today"] == {"ops": 5, "bytes": 500}

    @pytest.mark.asyncio
    async def test_backward_compat_old_state_no_s3_key(self):
        from agentstore.usage import S3Metrics, UsageService

        storage = FakeStorage()
        storage.objects["usage/state.json"] = json.dumps({"days": {}})
        storage.etags["usage/state.json"] = 1
        s3 = S3Metrics("dev-x")
        u = UsageService(storage=storage, daily_limit=0, device_id="dev-x", s3_metrics=s3)
        await u.load()
        u.record("episodes", 10, 5)
        await u.flush()
        remote = json.loads(storage.objects["usage/state.json"])
        assert "s3" not in remote
        assert u.today_total() == 15


class TestLancedbMetricsSampling:
    """sample_lancedb: store-kind attribute compat (base on >=0.41 vs legacy scheme),
    non-s3 filtering, and process-wide registration idempotence."""

    @staticmethod
    def _point(name, attrs, value):
        import types

        return types.SimpleNamespace(name=name, attributes=attrs, value=value)

    def _install_fake_lancedb(self, monkeypatch, points):
        import sys
        import types

        import agentstore.usage as usage_mod

        calls = {"register": 0}
        fake = types.ModuleType("lancedb._lancedb")

        def _register():
            calls["register"] += 1

        fake.register_lancedb_metrics_recorder = _register
        fake.snapshot_lancedb_metrics = lambda: points
        monkeypatch.setitem(sys.modules, "lancedb._lancedb", fake)
        monkeypatch.setattr(usage_mod, "_lancedb_metrics_registered", False)
        return calls

    def test_base_attribute_recorded(self, monkeypatch):
        from agentstore.usage import S3Metrics

        points = [
            self._point("lance_object_store_requests_total", {"operation": "get", "base": "s3"}, 7),
            self._point("lance_object_store_request_bytes_total", {"operation": "get", "base": "s3"}, 2048),
        ]
        self._install_fake_lancedb(monkeypatch, points)
        m = S3Metrics("dev-x")
        m.sample_lancedb()
        pending = m.swap_pending()
        today = list(pending.keys())[0]
        assert pending[today]["by_scope"]["vectors"]["get"] == {"count": 7, "bytes": 2048}
        assert pending[today]["by_op"]["get"] == {"count": 7, "bytes": 2048}

    def test_legacy_scheme_attribute_still_accepted(self, monkeypatch):
        from agentstore.usage import S3Metrics

        points = [
            self._point("lance_object_store_requests_total", {"operation": "put", "scheme": "s3"}, 3),
        ]
        self._install_fake_lancedb(monkeypatch, points)
        m = S3Metrics("dev-x")
        m.sample_lancedb()
        pending = m.swap_pending()
        today = list(pending.keys())[0]
        assert pending[today]["by_scope"]["vectors"]["put"]["count"] == 3

    def test_non_s3_points_skipped(self, monkeypatch):
        from agentstore.usage import S3Metrics

        points = [
            self._point("lance_object_store_requests_total", {"operation": "get", "base": "file"}, 9),
            self._point("lance_object_store_requests_total", {"operation": "get"}, 5),
        ]
        self._install_fake_lancedb(monkeypatch, points)
        m = S3Metrics("dev-x")
        m.sample_lancedb()
        assert m.swap_pending() == {}

    def test_register_idempotent(self, monkeypatch):
        import agentstore.usage as usage_mod

        calls = self._install_fake_lancedb(monkeypatch, [])
        assert usage_mod.register_lancedb_metrics() is True
        assert usage_mod.register_lancedb_metrics() is True
        assert calls["register"] == 1

    def test_register_unavailable_runtime_degrades(self, monkeypatch):
        import sys

        import agentstore.usage as usage_mod

        monkeypatch.setitem(sys.modules, "lancedb._lancedb", None)  # import fails
        monkeypatch.setattr(usage_mod, "_lancedb_metrics_registered", False)
        assert usage_mod.register_lancedb_metrics() is False


class TestUsageSelfFlushGate:
    """Self-excited loop guard: usage-scope self-ops never trigger a flush, but are
    re-queued (not dropped) and piggyback on the next real flush."""

    @pytest.mark.asyncio
    async def test_usage_scope_only_skips_io_and_requeues(self, monkeypatch):
        from agentstore.usage import S3Metrics, UsageService

        monkeypatch.setattr(S3Metrics, "sample_lancedb", lambda self: None)
        storage = FakeStorage()
        s3 = S3Metrics("dev-x")
        s3.record("get", 100, "usage")
        s3.record("put", 100, "usage")
        u = UsageService(storage=storage, daily_limit=0, device_id="dev-x", s3_metrics=s3)
        await u.flush()
        assert "usage/state.json" not in storage.objects  # no self-triggered I/O
        snapshot = s3.snapshot()  # re-queued, not dropped with the swap
        today = list(snapshot.keys())[0]
        assert snapshot[today]["by_scope"]["usage"]["get"]["count"] == 1
        assert snapshot[today]["by_scope"]["usage"]["put"]["count"] == 1

    @pytest.mark.asyncio
    async def test_mixed_scopes_flush_piggybacks_usage(self, monkeypatch):
        from agentstore.usage import S3Metrics, UsageService, _today

        monkeypatch.setattr(S3Metrics, "sample_lancedb", lambda self: None)
        storage = FakeStorage()
        s3 = S3Metrics("dev-x")
        s3.record("get", 100, "usage")
        s3.record("put", 500, "memory")
        u = UsageService(storage=storage, daily_limit=0, device_id="dev-x", s3_metrics=s3)
        await u.flush()
        remote = json.loads(storage.objects["usage/state.json"])
        dev = remote["s3"][_today()]["dev-x"]
        assert dev["by_scope"]["usage"]["get"]["count"] == 1
        assert dev["by_scope"]["memory"]["put"]["count"] == 1

    @pytest.mark.asyncio
    async def test_cancelled_flush_requeues_batch(self, monkeypatch):
        """stop() cancels the flush loop mid-CAS: the swapped-out batch must be re-queued
        (CancelledError is BaseException, passes the generic except) so stop()'s final
        flush can persist it (regression guard for the shutdown-cancel loss path)."""
        import asyncio

        from agentstore.usage import S3Metrics, UsageService, _today

        monkeypatch.setattr(S3Metrics, "sample_lancedb", lambda self: None)

        class BlockingStorage(FakeStorage):
            def __init__(self):
                super().__init__()
                self.entered = asyncio.Event()

            async def read_with_etag(self, key):
                self.entered.set()
                await asyncio.Event().wait()  # blocks until the task is cancelled

        storage = BlockingStorage()
        s3 = S3Metrics("dev-x")
        s3.record("get", 100, "memory")
        u = UsageService(storage=storage, daily_limit=0, device_id="dev-x", s3_metrics=s3)
        u.record("episodes", 50, 25)
        task = asyncio.create_task(u.flush())
        await storage.entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert u._pending[_today()]["episodes"] == {"prompt": 50, "completion": 25}
        assert s3.snapshot()[_today()]["by_scope"]["memory"]["get"]["count"] == 1


class TestLifespanMetricsOrdering:
    """A1 regression guard: the lancedb metrics recorder must be installed BEFORE
    MemoryService init creates the first LanceDB store (late registration records
    nothing, verified on lancedb 0.41.0)."""

    @pytest.mark.asyncio
    async def test_register_runs_before_get_service(self, monkeypatch):
        import sys

        import agentstore.usage as usage_mod
        import api_server

        order: list[str] = []
        monkeypatch.setattr(usage_mod, "register_lancedb_metrics", lambda: order.append("register") or True)

        async def fake_get_service():
            order.append("get_service")
            return object()

        async def noop(*args, **kwargs):
            return None

        monkeypatch.setattr(api_server, "get_service", fake_get_service)
        for name in (
            "start_usage",
            "stop_usage",
            "start_sync",
            "stop_sync",
            "start_consolidation",
            "stop_consolidation",
        ):
            monkeypatch.setattr(api_server, name, noop)
        # Skip the real MCP mount (irrelevant here): force the ImportError fallback path
        monkeypatch.setitem(sys.modules, "mcp_server", None)

        from fastapi import FastAPI

        async with api_server.lifespan(FastAPI()):
            pass
        assert order == ["register", "get_service"]
