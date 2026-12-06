"""Incremental add (per-session inference checkpoint) regression tests (p-cost1)

Covers: first-write full send + checkpoint create / append sends only new tail /
no-new-message skip / checkpoint loss degrades to legacy send / verbatim (infer=false)
writes advance the checkpoint / checkpoint write failure non-fatal / concurrent bare
adds serialized by the per-session lock (no cross-request delta leakage).
"""

import json

import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.storage.factory import get_file_storage

_CONFIG = """
identity:
  user_id: default
storage:
  backend: local
  path: ./data
vector_store:
  provider: qdrant
  qdrant:
    path: /tmp/qdrant
llm:
  provider: openai
  config:
    model: test-model
    openai_base_url: http://127.0.0.1:9
    api_key: dummy
embedder:
  provider: fastembed
  config:
    model: intfloat/multilingual-e5-large
"""


class _SpyMemory:
    """Captures add() calls (no real mem0/LLM invocation)"""

    def __init__(self):
        self.calls: list[dict] = []
        self._next_id = 0

    def add(self, **kwargs):
        self._next_id += 1
        self.calls.append(kwargs)
        return {
            "results": [
                {
                    "id": f"m{self._next_id}",
                    "memory": "extracted: " + str(kwargs.get("messages", [{}])[0].get("content", ""))[:60],
                }
            ]
        }

    def delete(self, memory_id):
        pass

    def get_all(self, **_kw):
        return {"results": []}

    def update(self, *_a, **_kw):
        pass


def _svc(tmp_path, monkeypatch, config_text=_CONFIG):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(config_text)
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    svc._device_id = "testdev"  # Pin daily aggregate session suffix (no real ~/.agentstore/device_id I/O)
    spy = _SpyMemory()
    monkeypatch.setattr(svc, "_memory", spy)
    storage = get_file_storage(backend="local", storage_path=str(tmp_path / "store"))
    monkeypatch.setattr(svc, "_storage", storage)
    return svc, spy, storage


def _checkpoint(storage, uid, sid):
    with open(f"{storage.storage_path}/recall/{uid}/{sid}/.add_checkpoint.json", encoding="utf-8") as f:
        return json.load(f)


@pytest.mark.asyncio
async def test_first_call_sends_all_and_writes_checkpoint(tmp_path, monkeypatch):
    """First call for a session: full messages sent, checkpoint created"""
    svc, spy, storage = _svc(tmp_path, monkeypatch)
    msgs = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ]
    r = await svc.add_messages(messages=msgs, user_id="u", session_id="s1")
    assert r["memories_created"] == 1
    assert len(spy.calls) == 1
    assert spy.calls[0]["messages"] == msgs
    assert _checkpoint(storage, "default", "s1")["merged_message_count"] == 2


@pytest.mark.asyncio
async def test_append_sends_only_new_tail(tmp_path, monkeypatch):
    """Second call appending messages: only the new tail goes to mem0"""
    svc, spy, storage = _svc(tmp_path, monkeypatch)
    await svc.add_messages(messages=[{"role": "user", "content": "m1"}], user_id="u", session_id="s1")
    await svc.add_messages(
        messages=[{"role": "assistant", "content": "m2"}, {"role": "user", "content": "m3"}],
        user_id="u",
        session_id="s1",
    )
    # mem0 saw only the 2 new messages on the second call
    assert len(spy.calls[1]["messages"]) == 2
    assert spy.calls[1]["messages"][0]["content"] == "m2"
    assert _checkpoint(storage, "default", "s1")["merged_message_count"] == 3


@pytest.mark.asyncio
async def test_no_new_messages_skips_llm(tmp_path, monkeypatch):
    """Idempotent retry (same messages again): mem0 not called, response flags skipped"""
    svc, spy, _ = _svc(tmp_path, monkeypatch)
    msgs = [{"role": "user", "content": "m1"}]
    await svc.add_messages(messages=msgs, user_id="u", session_id="s1")
    r = await svc.add_messages(messages=msgs, user_id="u", session_id="s1")
    assert r["memories_created"] == 0
    assert r.get("skipped") is True
    assert len(spy.calls) == 1  # second call never reached mem0


@pytest.mark.asyncio
async def test_checkpoint_loss_degrades_to_legacy_send(tmp_path, monkeypatch):
    """Checkpoint file deleted: next call sends the caller's batch as-is (legacy
    behavior), never skips -- no data loss."""
    svc, spy, storage = _svc(tmp_path, monkeypatch)
    msgs = [{"role": "user", "content": "m1"}, {"role": "user", "content": "m2"}]
    await svc.add_messages(messages=msgs, user_id="u", session_id="s1")
    import os

    os.remove(f"{storage.storage_path}/recall/default/s1/.add_checkpoint.json")
    r = await svc.add_messages(messages=msgs, user_id="u", session_id="s1")
    assert len(spy.calls[1]["messages"]) == 2  # caller's batch passed through (legacy)
    assert r["memories_created"] == 1


@pytest.mark.asyncio
async def test_verbatim_writes_advance_checkpoint(tmp_path, monkeypatch):
    """Mixed infer interleave (regression): infer=false writes (artifact events,
    remember-flow) share the session with auto-capture and must advance the checkpoint,
    so a later infer=true call never re-distills verbatim messages."""
    svc, spy, storage = _svc(tmp_path, monkeypatch)
    await svc.add_messages(messages=[{"role": "user", "content": "m1"}], user_id="u", session_id="s1", infer=True)
    await svc.add_messages(
        messages=[{"role": "user", "content": "File edit: /tmp/x.py"}], user_id="u", session_id="s1", infer=False
    )
    assert _checkpoint(storage, "default", "s1")["merged_message_count"] == 2
    r = await svc.add_messages(messages=[{"role": "user", "content": "m2"}], user_id="u", session_id="s1", infer=True)
    sent = [m["content"] for m in spy.calls[-1]["messages"]]
    assert sent == ["m2"]  # verbatim message NOT re-distilled
    assert r.get("skipped") is None


@pytest.mark.asyncio
async def test_checkpoint_write_failure_non_fatal(tmp_path, monkeypatch):
    """Checkpoint store failure: add still succeeds, logged as warning"""
    svc, spy, storage = _svc(tmp_path, monkeypatch)

    class _CheckpointOnlyFail:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        async def store(self, path, data, **kw):
            if path.endswith(".add_checkpoint.json"):
                raise OSError("s3 down")
            return await self._inner.store(path, data, **kw)

    monkeypatch.setattr(svc, "_storage", _CheckpointOnlyFail(storage))
    r = await svc.add_messages(messages=[{"role": "user", "content": "m1"}], user_id="u", session_id="s1")
    assert r["memories_created"] == 1  # still succeeded
    assert len(spy.calls) == 1


@pytest.mark.asyncio
async def test_concurrent_bare_adds_serialized_no_crossing(tmp_path, monkeypatch):
    """Race regression (2026-11-24 lme-48q incident): concurrent bare adds (no
    session_id -> all fold into the shared daily aggregate session) are serialized
    by the per-session add lock, so one request's messages never enter another
    request's extraction delta. Pre-fix, the unlocked read-merge-write of the shared
    messages.json plus the non-atomic checkpoint cross-wrote one request's facts
    into another request's namespace."""
    import asyncio as aio
    import threading
    import time

    svc, spy, storage = _svc(tmp_path, monkeypatch)
    entered = threading.Event()
    release = threading.Event()

    class _GateSpy(_SpyMemory):
        def add(self, **kwargs):
            r = super().add(**kwargs)
            entered.set()
            release.wait(10)  # hold inside the mem0 call until the test releases
            return r

    gate = _GateSpy()
    monkeypatch.setattr(svc, "_memory", gate)

    task_a = aio.create_task(svc.add_messages(messages=[{"role": "user", "content": "marker-A"}], user_id="u"))
    await aio.to_thread(entered.wait, 5)  # A is inside mem0, holding the session lock
    task_b = aio.create_task(svc.add_messages(messages=[{"role": "user", "content": "marker-B"}], user_id="u"))
    await aio.sleep(0.3)

    sid = f"manual-adds-{time.strftime('%Y%m%d')}-testdev"
    try:
        # While A holds the lock, B must not have reached mem0 nor merged into the session
        assert len(gate.calls) == 1  # pre-fix: B races into mem0 -> 2
        with open(f"{storage.storage_path}/recall/default/{sid}/messages.json", encoding="utf-8") as f:
            assert [m["content"] for m in json.load(f)["messages"]] == ["marker-A"]  # pre-fix: B merged in
    finally:
        release.set()
    ra, rb = await aio.gather(task_a, task_b)
    assert ra["memories_created"] == 1 and rb["memories_created"] == 1
    # B's delta contains only its own message (A advanced the checkpoint first)
    assert gate.calls[1]["messages"] == [{"role": "user", "content": "marker-B"}]
    assert _checkpoint(storage, "default", sid)["merged_message_count"] == 2


@pytest.mark.asyncio
async def test_delete_session_waits_for_inflight_add_no_checkpoint_resurrection(tmp_path, monkeypatch):
    """delete_session vs in-flight add race (o3 review F1, 2026-11-24): pre-fix,
    delete_session took no lock, so a delete running while an add was parked inside
    mem0 wiped the session objects mid-flight; the add's later checkpoint advance then
    resurrected .add_checkpoint.json under the wiped prefix. Since the daily aggregate
    session name (manual-adds-<date>) is deterministic and reused, the stale checkpoint
    would silently skip distillation (total <= last_count) on subsequent adds.
    Post-fix, delete_session holds the same per-session lock: it runs after the add
    completes and wipes everything including the checkpoint."""
    import asyncio as aio
    import os
    import threading
    import time

    svc, spy, storage = _svc(tmp_path, monkeypatch)
    entered = threading.Event()
    release = threading.Event()

    class _GateSpy(_SpyMemory):
        def add(self, **kwargs):
            r = super().add(**kwargs)
            entered.set()
            release.wait(10)  # hold inside the mem0 call until the test releases
            return r

    gate = _GateSpy()
    monkeypatch.setattr(svc, "_memory", gate)

    sid = f"manual-adds-{time.strftime('%Y%m%d')}-testdev"
    task_add = aio.create_task(svc.add_messages(messages=[{"role": "user", "content": "marker-A"}], user_id="u"))
    await aio.to_thread(entered.wait, 5)  # add holds the session lock inside mem0
    task_del = aio.create_task(svc.delete_session(user_id="u", session_id=sid))
    await aio.sleep(0.3)

    msgs = f"{storage.storage_path}/recall/default/{sid}/messages.json"
    ckpt = f"{storage.storage_path}/recall/default/{sid}/.add_checkpoint.json"
    try:
        # While the add holds the lock, the delete must not have wiped anything
        assert os.path.exists(msgs)  # pre-fix: delete already removed it
    finally:
        release.set()
    _, rd = await aio.gather(task_add, task_del)
    # The add completed (messages + meta + checkpoint written) before the delete ran,
    # so the wipe removed the checkpoint too -- no resurrection under the deleted prefix
    assert rd["deleted_objects"] >= 2
    assert not os.path.exists(msgs)
    assert not os.path.exists(ckpt)
