"""Task checkpoint tests (p7-s2, all-deterministic fakes, no network)

Covers: pending_todos status filtering, parse_task error handling/required field validation, compose text form,
_tasks_pass full gates (active session skip/interrupt snapshot/idempotent skip/completion delete/replacement/rate limit),
/tasks/active endpoint scene filtering.
"""

import json
import os
import time

import pytest

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from agentstore.consolidation_service import ConsolidationService
from agentstore.llm_client import AgentStoreConfig
from agentstore.models import MemoryItem, SearchResult
from agentstore.storage.factory import get_file_storage
from agentstore.task import compose_task_text, parse_task, pending_todos, transcript_tail

CONFIG = os.environ["AGENTSTORE_CONFIG"]

NOW_MS = int(time.time() * 1000)
OLD_MS = NOW_MS - 7200_000  # 2 hours ago (exceeds 1800s interrupt threshold)


class TestTaskUtils:
    def test_pending_todos_filters(self):
        todos = [
            {"content": "做完的", "status": "completed"},
            {"content": "进行中", "status": "in_progress"},
            {"content": "待做", "status": "pending"},
            {"content": "取消的", "status": "cancelled"},
            {"content": "", "status": "pending"},  # Empty content filtered
        ]
        assert pending_todos(todos) == ["进行中", "待做"]
        assert pending_todos([]) == []
        assert pending_todos(None) == []

    def test_parse_task_valid_and_fence(self):
        task, err = parse_task('[{"goal": "修 401", "current_step": "已定位配置覆盖"}]')
        assert err is None and task["goal"] == "修 401" and "blocker" not in task
        task2, _ = parse_task('```json\n[{"goal": "g", "current_step": "c", "blocker": "b"}]\n```')
        assert task2["blocker"] == "b"

    def test_parse_task_missing_required(self):
        assert parse_task('[{"goal": "", "current_step": "c"}]')[1]
        assert parse_task("垃圾输出")[1]

    def test_transcript_tail_truncates(self):
        export = {
            "messages": [
                {"info": {"role": "user"}, "parts": [{"type": "text", "text": "x" * 900}]},
                {
                    "info": {"role": "assistant"},
                    "parts": [
                        {"type": "tool", "tool": "bash", "state": {}},  # Tool parts excluded
                        {"type": "text", "text": "回答"},
                    ],
                },
            ]
        }
        tail = transcript_tail(export, limit=100)
        assert tail.endswith("回答") and len(tail) <= 100

    def test_compose_text(self):
        text = compose_task_text({"goal": "g", "current_step": "c", "blocker": "b"}, ["待办1"], "/proj", "2026-10-28")
        assert "[Task] g" in text and "Pending: 待办1" in text and "Blocker: b" in text


# ---------------------------------------------------------------------------
# _tasks_pass integration
# ---------------------------------------------------------------------------


class FakeService:
    """Fake with task memory stub (type=task memories go through _upserts/_task_mems)

    F7/#20b: card creation path changed from mem0.add to upsert_managed_card (deterministic ID + idempotent upsert).
    """

    def __init__(self, storage):
        self._storage = storage
        self._canonical_user_id = "default"
        self._upserts = []
        self._deleted = []
        self._task_mems: dict[str, str] = {}  # sid → memory_id

    async def upsert_managed_card(self, user_id, card_id, text, metadata):
        self._upserts.append({"user_id": user_id, "card_id": card_id, "text": text, "metadata": metadata})
        sid = metadata.get("session_id")
        if sid:
            self._task_mems[sid] = card_id
        return card_id

    async def get_all_memories(self, user_id):
        items = [
            MemoryItem(
                id=mid,
                memory="【任务】...",
                user_id="default",
                metadata={"type": "task", "status": "in_progress", "session_id": sid},
            )
            for sid, mid in self._task_mems.items()
        ]
        return SearchResult(results=items, total=len(items))

    async def search_memory(self, query, user_id, top_k=10, filters=None, search_mode=None, bm25_k=1.5):
        return SearchResult(results=[], total=0)

    async def delete_memory(self, memory_id):
        self._deleted.append(memory_id)
        self._task_mems = {s: m for s, m in self._task_mems.items() if m != memory_id}

    async def get_session_episodes(self, user_id, session_id):
        return []


async def _write_session(storage, sid, todos, updated_ms=OLD_MS):
    """Write sync cursor + todo.json + export.json triples to local storage"""
    cursor = {sid: {"updated": updated_ms}}
    await storage.store("sync/cursor.json", json.dumps(cursor), overwrite=True)
    if todos is not None:
        await storage.store(f"sessions/default/{sid}/todo.json", json.dumps(todos), overwrite=True)
    export = {
        "info": {"id": sid, "directory": "/work/proj", "time": {"updated": updated_ms}},
        "messages": [{"info": {"role": "user"}, "parts": [{"type": "text", "text": "改向量桶迁移"}]}],
    }
    await storage.store(f"sessions/default/{sid}/export.json", json.dumps(export), overwrite=True)


@pytest.fixture
def env(tmp_path):
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    service = FakeService(storage)
    svc = ConsolidationService(AgentStoreConfig(CONFIG), service)
    return svc, service, storage


GOOD_TASK_LLM = '[{"goal": "实现向量桶迁移", "current_step": "平移写完待校验", "blocker": ""}]'


class TestTasksPass:
    @pytest.mark.asyncio
    async def test_snapshot_interrupted_session(self, env, monkeypatch):
        svc, service, storage = env
        await _write_session(storage, "ses_a", [{"content": "写完校验", "status": "pending"}])
        monkeypatch.setattr(svc, "_call_llm", lambda p: GOOD_TASK_LLM)
        out = await svc._tasks_pass({})
        assert out["snapshotted"] == 1
        up = service._upserts[0]
        assert up["metadata"]["type"] == "task" and up["metadata"]["status"] == "in_progress"
        assert up["metadata"]["pending"] == ["写完校验"]
        assert up["metadata"]["scene"] == "/work/proj"
        assert "[Task]" in up["text"]
        # F7/#20b: card ID is deterministic uuid5, state reference consistent with formula
        assert up["card_id"] == svc._task_card_id("ses_a")

    @pytest.mark.asyncio
    async def test_active_session_skipped(self, env, monkeypatch):
        svc, service, storage = env
        await _write_session(
            storage, "ses_live", [{"content": "待办", "status": "pending"}], updated_ms=NOW_MS
        )  # Just updated, still active
        monkeypatch.setattr(svc, "_call_llm", lambda p: GOOD_TASK_LLM)
        out = await svc._tasks_pass({})
        assert out["snapshotted"] == 0
        assert any("still active" in s["reason"] for s in out["skipped"])

    @pytest.mark.asyncio
    async def test_completed_deletes_task_card(self, env, monkeypatch):
        svc, service, storage = env
        # First snapshot (has unfinished todo)
        await _write_session(storage, "ses_b", [{"content": "待办", "status": "pending"}])
        monkeypatch.setattr(svc, "_call_llm", lambda p: GOOD_TASK_LLM)
        state = {}
        await svc._tasks_pass(state)
        assert service._task_mems.get("ses_b")
        # todos all green → task card deleted + state marked done
        await _write_session(storage, "ses_b", [{"content": "待办", "status": "completed"}])
        out = await svc._tasks_pass(state)
        assert out["completed"] == 1
        assert not service._task_mems
        assert state["tasks"]["ses_b"]["status"] == "done"

    @pytest.mark.asyncio
    async def test_idempotent_skip_same_todo(self, env, monkeypatch):
        svc, service, storage = env
        await _write_session(storage, "ses_c", [{"content": "待办", "status": "pending"}])
        monkeypatch.setattr(svc, "_call_llm", lambda p: GOOD_TASK_LLM)
        state = {}
        await svc._tasks_pass(state)
        out2 = await svc._tasks_pass(state)
        assert out2["snapshotted"] == 0  # todos unchanged → idempotent skip
        assert len(service._upserts) == 1

    @pytest.mark.asyncio
    async def test_todo_change_replaces_card(self, env, monkeypatch):
        svc, service, storage = env
        await _write_session(storage, "ses_d", [{"content": "待办A", "status": "pending"}])
        monkeypatch.setattr(svc, "_call_llm", lambda p: GOOD_TASK_LLM)
        state = {}
        await svc._tasks_pass(state)
        old_id = service._task_mems["ses_d"]
        await _write_session(
            storage, "ses_d", [{"content": "待办A", "status": "completed"}, {"content": "待办B", "status": "pending"}]
        )
        out = await svc._tasks_pass(state)
        assert out["snapshotted"] == 1
        # F7/#20b: deterministic ID upsert in-place update — ID unchanged, no card deletion, still only one entry store-wide
        assert service._task_mems["ses_d"] == old_id
        assert old_id not in service._deleted
        assert len(service._upserts) == 2

    @pytest.mark.asyncio
    async def test_legacy_random_id_card_replaced(self, env, monkeypatch):
        """F7/#20b: pre-fix random ID cards cleaned up during replacement and replaced with deterministic ID new card"""
        svc, service, storage = env
        await _write_session(storage, "ses_legacy", [{"content": "待办", "status": "pending"}])
        service._task_mems["ses_legacy"] = "random-old-id"  # Existing old card
        monkeypatch.setattr(svc, "_call_llm", lambda p: GOOD_TASK_LLM)
        out = await svc._tasks_pass({})
        assert out["snapshotted"] == 1
        assert "random-old-id" in service._deleted
        assert service._task_mems["ses_legacy"] == svc._task_card_id("ses_legacy")

    @pytest.mark.asyncio
    async def test_lock_blocks_second_device(self, tmp_path, monkeypatch):
        """F7/#18: when another device holds lock, this device skips session (no blocking, no card created); processable after unlock"""
        storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        svc_a = ConsolidationService(AgentStoreConfig(CONFIG), FakeService(storage), device_id="devA")
        svc_b = ConsolidationService(AgentStoreConfig(CONFIG), FakeService(storage), device_id="devB")
        await _write_session(storage, "ses_lock", [{"content": "待办", "status": "pending"}])
        monkeypatch.setattr(svc_a, "_call_llm", lambda p: GOOD_TASK_LLM)
        monkeypatch.setattr(svc_b, "_call_llm", lambda p: GOOD_TASK_LLM)

        assert await svc_a._try_lock("ses_lock") is True
        out = await svc_b._tasks_pass({})
        assert out["snapshotted"] == 0
        assert any("locked" in s["reason"] for s in out["skipped"])
        assert not svc_b._service._upserts

        await svc_a._unlock("ses_lock")
        out2 = await svc_b._tasks_pass({})
        assert out2["snapshotted"] == 1

    @pytest.mark.asyncio
    async def test_rate_limit_per_window(self, env, monkeypatch):
        svc, service, storage = env
        for i in range(3):
            await storage.store(
                f"sessions/default/ses_{i}/todo.json",
                json.dumps([{"content": f"待办{i}", "status": "pending"}]),
                overwrite=True,
            )
            export = {
                "info": {"id": f"ses_{i}", "directory": "/p", "time": {"updated": OLD_MS}},
                "messages": [{"info": {"role": "user"}, "parts": [{"type": "text", "text": "干活"}]}],
            }
            await storage.store(f"sessions/default/ses_{i}/export.json", json.dumps(export), overwrite=True)
        cursor = {f"ses_{i}": {"updated": OLD_MS} for i in range(3)}
        await storage.store("sync/cursor.json", json.dumps(cursor), overwrite=True)
        monkeypatch.setattr(svc, "_call_llm", lambda p: GOOD_TASK_LLM)
        out = await svc._tasks_pass({})
        assert out["snapshotted"] == 2  # max_per_window=2 rate limit

    @pytest.mark.asyncio
    async def test_disabled(self, env):
        svc, _, _ = env
        svc._tasks_cfg = {**svc._tasks_cfg, "enabled": False}
        out = await svc._tasks_pass({})
        assert out["ran"] is False


class TestTasksPassObservability:
    """#22: tasks pass skip reason observability — error class audited, normal skip logged as summary"""

    def _audit_records(self, tmp_path, sid):
        audit_dir = tmp_path / "audit"
        if not audit_dir.exists():
            return []
        return [json.loads(p.read_text()) for p in audit_dir.rglob(f"*-{sid}.json")]

    @pytest.mark.asyncio
    async def test_llm_failure_audited(self, env, tmp_path, monkeypatch):
        """LLM consecutive failures → out["skipped"] includes reason, and action=skipped audit logged (T8 gap fix)"""
        svc, service, storage = env
        await _write_session(storage, "ses_llmfail", [{"content": "待办", "status": "pending"}])

        def _boom(prompt):
            raise RuntimeError("网关 502")

        monkeypatch.setattr(svc, "_call_llm", _boom)
        out = await svc._tasks_pass({})
        assert out["snapshotted"] == 0
        assert any("LLM call failed" in s["reason"] for s in out["skipped"])
        records = self._audit_records(tmp_path, "ses_llmfail")
        assert len(records) == 1
        rec = records[0]
        assert rec["pass"] == "task" and rec["action"] == "skipped"
        assert "LLM call failed" in rec["reason"] and "网关 502" in rec["reason"]
        assert rec["ts"] > 0

    @pytest.mark.asyncio
    async def test_card_write_failure_audited(self, env, tmp_path, monkeypatch):
        """Task card upsert exception → action=skipped audit logged"""
        svc, service, storage = env
        await _write_session(storage, "ses_upsertfail", [{"content": "待办", "status": "pending"}])
        monkeypatch.setattr(svc, "_call_llm", lambda p: GOOD_TASK_LLM)

        async def _boom(**kwargs):
            raise RuntimeError("向量库连接断")

        monkeypatch.setattr(service, "upsert_managed_card", _boom)
        out = await svc._tasks_pass({})
        assert out["snapshotted"] == 0
        assert any("task card write failed" in s["reason"] for s in out["skipped"])
        records = self._audit_records(tmp_path, "ses_upsertfail")
        assert len(records) == 1
        assert records[0]["action"] == "skipped" and "task card write failed" in records[0]["reason"]

    @pytest.mark.asyncio
    async def test_normal_skip_no_audit_but_summary_log(self, env, tmp_path, monkeypatch, caplog):
        """Active session normal skip → no audit (flood prevention), but summary log includes cursor scale and reason clustering"""
        import logging

        svc, service, storage = env
        await _write_session(storage, "ses_live", [{"content": "待办", "status": "pending"}], updated_ms=NOW_MS)
        monkeypatch.setattr(svc, "_call_llm", lambda p: GOOD_TASK_LLM)
        with caplog.at_level(logging.INFO):
            out = await svc._tasks_pass({})
        assert out["snapshotted"] == 0
        assert self._audit_records(tmp_path, "ses_live") == []  # Normal skip, no audit logged
        summary = [r for r in caplog.records if "tasks pass round" in r.getMessage()]
        assert len(summary) == 1
        msg = summary[0].getMessage()
        assert "cursor=1" in msg and "skipped=1" in msg and "session still active" in msg
