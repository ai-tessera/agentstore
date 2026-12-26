"""Event sync service tests (p3-s6)

Poll OpenCode serve REST → S3 export.json + cursor; restore reads back.
"""

import json
import os

import httpx
import pytest

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from agentstore.llm_client import AgentStoreConfig
from agentstore.storage.factory import get_file_storage
from agentstore.sync_service import SyncService

SESSIONS = [
    {
        "id": "ses_a",
        "title": "会话A",
        "directory": "/tmp/x",
        "time": {"created": 1000, "updated": 2000},
    },
    {
        "id": "ses_b",
        "title": "会话B",
        "directory": "/tmp/x",
        "time": {"created": 1000, "updated": 3000},
    },
]

MESSAGES = {
    "ses_a": [{"info": {"id": "m1", "role": "user"}, "parts": [{"type": "text", "text": "你好"}]}],
    "ses_b": [{"info": {"id": "m2", "role": "user"}, "parts": [{"type": "text", "text": "在吗"}]}],
}


def make_transport(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/global/health":
        return httpx.Response(200, json={"healthy": True, "version": "test"})
    if request.url.path == "/session":
        return httpx.Response(200, json=SESSIONS)
    if request.url.path.startswith("/session/") and request.url.path.endswith("/message"):
        sid = request.url.path.split("/")[2]
        return httpx.Response(200, json=MESSAGES.get(sid, []))
    return httpx.Response(404, json={"error": "not found"})


@pytest.fixture
def service(tmp_path):
    config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    svc = SyncService(config, storage, "default")
    return svc


class _PausedBudget:
    def s3_exceeded(self):
        return True


@pytest.mark.asyncio
async def test_poll_once_s3_gate_pauses_before_network(service):
    service._usage = _PausedBudget()
    stats = await service.poll_once(s3_gate=True)
    assert stats["s3_budget_exceeded"] is True
    assert stats["synced"] == 0
    assert stats["errors"] == []


@pytest.mark.asyncio
async def test_poll_once_manual_bypasses_s3_gate(service, monkeypatch):
    service._usage = _PausedBudget()
    transport = httpx.MockTransport(make_transport)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))
    stats = await service.poll_once()  # default: manual/interactive callers are not paused
    assert stats["synced"] == 2
    assert "s3_budget_exceeded" not in stats


@pytest.mark.asyncio
async def test_poll_once_writes_exports(service, monkeypatch):
    transport = httpx.MockTransport(make_transport)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))

    stats = await service.poll_once()
    assert stats["synced"] == 2
    assert stats["errors"] == []

    # export.json is isomorphic to opencode export
    data = await service.read_session_export("ses_a")
    assert data["info"]["id"] == "ses_a"
    assert data["info"]["title"] == "会话A"
    assert len(data["messages"]) == 1
    assert data["messages"][0]["info"]["role"] == "user"

    # cursor updated
    synced = await service.list_synced_sessions()
    assert len(synced) == 2
    assert synced[0]["session_id"] == "ses_b"  # higher updated first


@pytest.mark.asyncio
async def test_second_poll_skips_unchanged(service, monkeypatch):
    transport = httpx.MockTransport(make_transport)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))

    await service.poll_once()
    stats = await service.poll_once()
    assert stats["synced"] == 0
    assert stats["skipped"] == 2


@pytest.mark.asyncio
async def test_poll_handles_unreachable(service, monkeypatch):
    def fail_transport(request):
        raise httpx.ConnectError("connection refused")

    transport = httpx.MockTransport(fail_transport)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))

    stats = await service.poll_once()
    assert stats["synced"] == 0
    assert len(stats["errors"]) == 1


@pytest.mark.asyncio
async def test_export_session_to_file(service, tmp_path, monkeypatch):
    transport = httpx.MockTransport(make_transport)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))

    await service.poll_once()
    dest = str(tmp_path / "out.json")
    await service.export_session("ses_b", dest)
    with open(dest) as f:
        data = json.load(f)
    assert data["info"]["id"] == "ses_b"


# ============ sync.directory=auto (cross-repo auto-discovery) ============

AUTO_SESSIONS = {
    "/proj/a": [
        {"id": "ses_pa", "title": "项目A会话", "directory": "/proj/a", "time": {"created": 1000, "updated": 2000}}
    ],
    "/proj/b": [
        {"id": "ses_pb", "title": "项目B会话", "directory": "/proj/b", "time": {"created": 1000, "updated": 2000}}
    ],
}


def _auto_service(tmp_path, directory):
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
storage: {{backend: local, path: {tmp_path}/data}}
sync: {{enabled: true, opencode_url: http://x, directory: "{directory}"}}
""")
    config = AgentStoreConfig(str(cfg_path))
    storage = get_file_storage(backend="local", storage_path=str(tmp_path / "store"))
    return SyncService(config, storage, "default")


def _auto_transport(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/global/health":
        return httpx.Response(200, json={"healthy": True, "version": "test"})
    if request.url.path == "/project":
        return httpx.Response(
            200,
            json=[
                {"id": "p1", "worktree": "/proj/a"},
                {"id": "p2", "worktree": "/proj/b"},
                {"id": "global", "worktree": "/"},  # global project excluded
                {"id": "p3"},  # no directory field, excluded
            ],
        )
    if request.url.path == "/session":
        d = request.url.params.get("directory", "")
        return httpx.Response(200, json=AUTO_SESSIONS.get(d, []))
    if "/message" in request.url.path:
        return httpx.Response(200, json=[])
    return httpx.Response(404)


@pytest.mark.asyncio
async def test_auto_discovers_all_projects(tmp_path, monkeypatch):
    svc = _auto_service(tmp_path, "auto")
    transport = httpx.MockTransport(_auto_transport)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))

    stats = await svc.poll_once()
    assert stats["synced"] == 2  # /proj/a and /proj/b sessions all synced
    assert stats["errors"] == []
    a = await svc.read_session_export("ses_pa")
    b = await svc.read_session_export("ses_pb")
    assert a["info"]["directory"] == "/proj/a"
    assert b["info"]["directory"] == "/proj/b"


@pytest.mark.asyncio
async def test_auto_discovery_failure_reports_error(tmp_path, monkeypatch):
    svc = _auto_service(tmp_path, "auto")

    def _boom(request):
        if request.url.path == "/global/health":
            return httpx.Response(200, json={"healthy": True, "version": "test"})
        return httpx.Response(503, json={"error": "down"})

    transport = httpx.MockTransport(_boom)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))

    stats = await svc.poll_once()
    assert stats["synced"] == 0
    assert any("discovery" in e for e in stats["errors"])


@pytest.mark.asyncio
async def test_single_directory_back_compat(tmp_path, monkeypatch):
    svc = _auto_service(tmp_path, "/proj/a")
    transport = httpx.MockTransport(_auto_transport)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))

    stats = await svc.poll_once()
    assert stats["synced"] == 1  # only pull single directory, skip /project
    assert await svc.read_session_export("ses_pa") is not None
    assert await svc.read_session_export("ses_pb") is None


# ------------------------------------------------------------------
# Incremental transcript layer (#7): active-change delta flush + checkpoint on quiet.
# ------------------------------------------------------------------

T0 = 1_000_000.0  # fake wall time (seconds) -> 1_000_000_000 ms


def _hot_state(updated_ms: int):
    return {
        "sessions": [
            {"id": "ses_a", "title": "A", "directory": "/tmp/x", "time": {"created": 1000, "updated": updated_ms}},
            {"id": "ses_b", "title": "B", "directory": "/tmp/x", "time": {"created": 1000, "updated": updated_ms}},
        ],
        "messages": {
            "ses_a": [_hot_msg("m1", "hello", 1000)],
            "ses_b": [_hot_msg("m2", "world", 2000)],
        },
    }


def _hot_msg(mid: str, text: str, created: int) -> dict:
    info = {"id": mid, "role": "user", "time": {"created": created}}
    return {"info": info, "parts": [{"type": "text", "text": text}]}


def _mutable_transport(state):
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/global/health":
            return httpx.Response(200, json={"healthy": True, "version": "test"})
        if request.url.path == "/session":
            return httpx.Response(200, json=state["sessions"])
        if request.url.path.startswith("/session/") and request.url.path.endswith("/message"):
            sid = request.url.path.split("/")[2]
            return httpx.Response(200, json=state["messages"].get(sid, []))
        return httpx.Response(404, json={"error": "not found"})

    return handle


def _fake_time(monkeypatch, t: float):
    monkeypatch.setattr("time.time", lambda: t)


def _patch_client(monkeypatch, state):
    """Patch httpx.AsyncClient with the mutable-state mock transport (capture the real
    class first -- re-referencing httpx.AsyncClient inside the lambda recurses)."""
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(_mutable_transport(state))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))


async def _raw_checkpoint(service, sid):
    async with service._storage.open(f"sessions/default/{sid}/export.json") as f:
        return f.read().decode("utf-8")


@pytest.mark.asyncio
async def test_active_change_delta_flush_then_checkpoint(service, monkeypatch):
    """Active change -> delta objects only (checkpoint untouched); quiet -> checkpoint."""
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)

    # First sync: no cursor entry -> checkpoint (base for any delta stream)
    stats = await service.poll_once()
    assert stats["synced"] == 2 and stats["checkpoints"] == 2 and stats["deltas"] == 0
    checkpoint_a = await _raw_checkpoint(service, "ses_a")

    # Activity bump 5s later, one NEW message in ses_a, ses_b content unchanged
    state["sessions"][0]["time"]["updated"] = int(T0 * 1000) + 5000
    state["sessions"][1]["time"]["updated"] = int(T0 * 1000) + 5000
    state["messages"]["ses_a"].append(
        {
            "info": {"id": "m3", "role": "assistant", "time": {"created": 3000}},
            "parts": [{"type": "text", "text": "hi"}],
        }
    )
    stats = await service.poll_once()
    assert stats["synced"] == 2 and stats["checkpoints"] == 0 and stats["deltas"] == 1
    assert await _raw_checkpoint(service, "ses_a") == checkpoint_a  # checkpoint NOT rewritten

    # Assembled view through the service read surface sees the delta tail
    assembled = await service.read_session_export("ses_a")
    assert [m["info"]["id"] for m in assembled["messages"]] == ["m1", "m3"]

    # Quiet window passes -> checkpoint merges the tail and clears delta objects.
    # Bump updated again: the previous delta poll already recorded T0+5s in the cursor,
    # so without a fresh serve-side change the round would skip (prev.updated >= updated).
    state["sessions"][0]["time"]["updated"] = int(T0 * 1000) + 8000
    state["sessions"][1]["time"]["updated"] = int(T0 * 1000) + 8000
    _fake_time(monkeypatch, T0 + 130)
    stats = await service.poll_once()
    assert stats["checkpoints"] == 2 and stats["deltas"] == 0
    assert "m3" in await _raw_checkpoint(service, "ses_a")
    assert await service._storage.list_files("sessions/default/ses_a/deltas", recursive=False) == []


@pytest.mark.asyncio
async def test_delta_edit_wins_and_message_removal(service, monkeypatch):
    """Edited message: delta overlays checkpoint. Removed message: delta dropped."""
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)
    await service.poll_once()  # checkpoint

    # Edit m1's text + revert m3-era: remove nothing yet; bump updated
    state["sessions"][0]["time"]["updated"] = int(T0 * 1000) + 5000
    state["messages"]["ses_a"] = [
        {"info": {"id": "m1", "role": "user", "time": {"created": 1000}}, "parts": [{"type": "text", "text": "edited"}]}
    ]
    stats = await service.poll_once()
    assert stats["checkpoints"] == 0 and stats["deltas"] == 1
    assembled = await service.read_session_export("ses_a")
    assert assembled["messages"][0]["parts"][0]["text"] == "edited"

    # Turn revert: m1 disappears from the serve side -> delta removed, hash dropped
    state["sessions"][0]["time"]["updated"] = int(T0 * 1000) + 9000
    state["messages"]["ses_a"] = []
    stats = await service.poll_once()
    assert stats["deltas"] == 0
    assert await service._storage.list_files("sessions/default/ses_a/deltas", recursive=False) == []
    # Checkpoint still carries the old content until the next checkpoint (documented lag)
    assembled = await service.read_session_export("ses_a")
    assert [m["info"]["id"] for m in assembled["messages"]] == ["m1"]
    # Fresh change so the round is not skipped, well inside the quiet window
    state["sessions"][0]["time"]["updated"] = int(T0 * 1000) + 12000
    _fake_time(monkeypatch, T0 + 200)
    await service.poll_once()  # quiet -> checkpoint materializes the removal
    assembled = await service.read_session_export("ses_a")
    assert assembled["messages"] == []


@pytest.mark.asyncio
async def test_max_staleness_forces_checkpoint_during_continuous_activity(service, monkeypatch):
    """Never-settling session: staleness cap forces a checkpoint despite active change."""
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)
    assert (await service.poll_once())["checkpoints"] == 2  # first checkpoint at T0

    # 2000s later (> 1800s max staleness), serve reports a fresh change (not quiet)
    _fake_time(monkeypatch, T0 + 2000)
    state["sessions"][0]["time"]["updated"] = int((T0 + 2000) * 1000)
    state["sessions"][1]["time"]["updated"] = int((T0 + 2000) * 1000)
    stats = await service.poll_once()
    assert stats["checkpoints"] == 2 and stats["deltas"] == 0


@pytest.mark.asyncio
async def test_backward_compat_legacy_cursor_initializes_delta_state(service, monkeypatch):
    """Pre-#7 cursor entries (no seq/hashes) -> checkpoint + delta state initialized."""
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)
    legacy = {
        "ses_a": {"updated": int(T0 * 1000) - 1000, "messages": 1, "synced_at": T0 - 10},
        "ses_b": {"updated": int(T0 * 1000) - 1000, "messages": 1, "synced_at": T0 - 10},
    }
    await service._storage.store("sync/cursor.json", json.dumps(legacy, ensure_ascii=False), overwrite=True)

    stats = await service.poll_once()
    assert stats["checkpoints"] == 2 and stats["deltas"] == 0
    async with service._storage.open("sync/cursor.json") as f:
        cursor = json.loads(f.read().decode("utf-8"))
    # Format v2: cursor entries carry scalars only; fingerprints live in sidecars
    assert cursor["ses_a"]["seq"] == 1 and "hashes" not in cursor["ses_a"]
    assert cursor["ses_b"]["seq"] == 1 and "hashes" not in cursor["ses_b"]
    assert "m1" in json.loads(await _read(service, "sync/hashes/0/ses_a.json"))
    assert "m2" in json.loads(await _read(service, "sync/hashes/0/ses_b.json"))


async def _read(service, path):
    async with service._storage.open(path) as f:
        return f.read().decode("utf-8")


# ------------------------------------------------------------------
# Cursor format v2 (2026-12-20): hashes split into per-session sidecars
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inline_hashes_migrated_to_sidecar_without_resync(service, monkeypatch):
    """v1 cursor (inline hashes) -> one poll migrates to sidecars; unchanged
    sessions are NOT re-synced (migration keeps `updated` scalars intact)."""
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)
    v1 = {
        "ses_a": {"updated": int(T0 * 1000), "messages": 1, "seq": 7, "hashes": {"m1": "aaaa1111bbbb"}},
        "ses_b": {"updated": int(T0 * 1000), "messages": 1, "seq": 3, "hashes": {"m2": "cccc2222dddd"}},
        "ses_gone": {"updated": 1, "messages": 0, "seq": 1, "hashes": {}},
    }
    await service._storage.store("sync/cursor.json", json.dumps(v1, ensure_ascii=False), overwrite=True)

    stats = await service.poll_once()
    assert stats["synced"] == 0 and stats["skipped"] == 2  # no re-sync, migration only

    cursor = json.loads(await _read(service, "sync/cursor.json"))
    assert all("hashes" not in entry for entry in cursor.values())
    assert cursor["ses_a"]["seq"] == 7  # scalars survive the split
    assert json.loads(await _read(service, "sync/hashes/0/ses_a.json")) == {"m1": "aaaa1111bbbb"}
    assert json.loads(await _read(service, "sync/hashes/0/ses_b.json")) == {"m2": "cccc2222dddd"}
    # Empty inline maps are stripped without a sidecar write (absent sidecar == {})
    with pytest.raises(FileNotFoundError):
        await _read(service, "sync/hashes/0/ses_gone.json")


@pytest.mark.asyncio
async def test_unchanged_sessions_never_touch_sidecar(service, monkeypatch):
    """Hot path: sessions skipped by the updated-gate cost zero sidecar I/O."""
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)
    await service.poll_once()  # seed v2 cursor + sidecars

    async def _boom(idx, sid):
        raise AssertionError(f"sidecar read on unchanged session {sid}")

    monkeypatch.setattr(service, "_load_hashes", _boom)
    stats = await service.poll_once()
    assert stats["synced"] == 0 and stats["skipped"] == 2  # no sidecar reads happened


@pytest.mark.asyncio
async def test_delta_diff_uses_sidecar_fingerprints(service, monkeypatch):
    """Round trip: checkpoint writes sidecar; edit -> delta diff driven by it."""
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)
    assert (await service.poll_once())["checkpoints"] == 2
    cursor = json.loads(await _read(service, "sync/cursor.json"))
    assert "hashes" not in cursor["ses_a"]

    # Edit m1 -> delta path must compare against the SIDECAR map, not the cursor
    state["sessions"][0]["time"]["updated"] = int(T0 * 1000) + 5000
    state["sessions"][1]["time"]["updated"] = int(T0 * 1000) + 5000
    state["messages"]["ses_a"] = [
        {"info": {"id": "m1", "role": "user", "time": {"created": 1000}}, "parts": [{"type": "text", "text": "edited"}]}
    ]
    stats = await service.poll_once()
    assert stats["deltas"] == 1 and stats["checkpoints"] == 0
    from agentstore import session_export

    sidecar = json.loads(await _read(service, "sync/hashes/0/ses_a.json"))
    assert sidecar == {"m1": session_export.message_hash(state["messages"]["ses_a"][0])}
    cursor = json.loads(await _read(service, "sync/cursor.json"))
    assert "hashes" not in cursor["ses_a"]  # still slim after the delta round


@pytest.mark.asyncio
async def test_missing_sidecar_forces_checkpoint_safe_degrade(service, monkeypatch):
    """Version-skew safety: a v2 slim entry WITHOUT its sidecar (e.g. written by
    a mixed-version fleet, or sidecar lost) forces a checkpoint, never a wrong delta."""
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)
    slim = {
        "ses_a": {"updated": int(T0 * 1000) - 5000, "messages": 1, "seq": 2, "snapshot_at": T0 - 10},
        "ses_b": {"updated": int(T0 * 1000) - 5000, "messages": 1, "seq": 2, "snapshot_at": T0 - 10},
    }
    await service._storage.store("sync/cursor.json", json.dumps(slim, ensure_ascii=False), overwrite=True)
    # No sidecars written on purpose

    stats = await service.poll_once()
    assert stats["checkpoints"] == 2 and stats["deltas"] == 0
    assert "m1" in json.loads(await _read(service, "sync/hashes/0/ses_a.json"))  # rebuilt


@pytest.mark.asyncio
async def test_migration_shrinks_whale_cursor(service, monkeypatch):
    """Effectiveness: a whale session's cursor entry shrinks to a fraction of v1."""
    whale_hashes = {f"m{i}": f"{i:012x}" for i in range(2000)}  # ~53 B/entry like prod
    v1 = {"ses_whale": {"updated": 1, "messages": 2000, "seq": 1, "hashes": whale_hashes}}
    v1_bytes = len(json.dumps(v1, ensure_ascii=False).encode("utf-8"))
    await service._storage.store("sync/cursor.json", json.dumps(v1, ensure_ascii=False), overwrite=True)

    cursor = await service._load_cursor(0)
    assert await service._migrate_inline_hashes(0, cursor) is True
    await service._save_cursor(0, cursor)

    v2_bytes = len((await _read(service, "sync/cursor.json")).encode("utf-8"))
    sidecar = json.loads(await _read(service, "sync/hashes/0/ses_whale.json"))
    assert sidecar == whale_hashes  # no data lost in the split
    assert v2_bytes < v1_bytes * 0.05  # 1.3MB-class v1 -> sub-100B scalars


@pytest.mark.asyncio
async def test_migration_idempotent_across_polls(service, monkeypatch):
    """Second poll after migration writes no extra sidecars for unchanged sessions."""
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)
    v1 = {"ses_a": {"updated": int(T0 * 1000), "messages": 1, "seq": 1, "hashes": {"m1": "aaaa1111bbbb"}}}
    await service._storage.store("sync/cursor.json", json.dumps(v1, ensure_ascii=False), overwrite=True)

    await service.poll_once()  # migrates
    first = await _read(service, "sync/cursor.json")

    saved = []
    real_save = service._save_hashes

    async def _spy(idx, sid, hashes):
        saved.append(sid)
        await real_save(idx, sid, hashes)

    monkeypatch.setattr(service, "_save_hashes", _spy)
    stats = await service.poll_once()  # nothing changed -> pure skip
    assert stats["skipped"] == 2 and saved == []
    assert await _read(service, "sync/cursor.json") == first  # cursor not even rewritten


@pytest.mark.asyncio
async def test_quiet_zero_disables_coalescing(service, monkeypatch):
    """export_quiet_seconds=0 -> legacy checkpoint-on-every-change behavior."""
    service._export_quiet_ms = 0
    state = _hot_state(int(T0 * 1000))
    _patch_client(monkeypatch, state)
    _fake_time(monkeypatch, T0)
    assert (await service.poll_once())["checkpoints"] == 2
    state["sessions"][0]["time"]["updated"] = int(T0 * 1000) + 5000
    state["sessions"][1]["time"]["updated"] = int(T0 * 1000) + 5000
    _fake_time(monkeypatch, T0 + 6)  # updated is in the past -> quiet immediately with 0s window
    stats = await service.poll_once()
    assert stats["checkpoints"] == 2 and stats["deltas"] == 0
