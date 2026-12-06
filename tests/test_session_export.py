"""Unit tests for agentstore.session_export (#7): checkpoint + per-message delta layout.

Covers: path helpers, canonical hashing, checkpoint/delta writers, msgid-keyed deletion,
and the assembly rule (delta-wins overlay, seq filtering, new-id ordering) including the
crash-window invariant (stale deltas below checkpoint_seq are ignored).
"""

import json

import pytest

from agentstore import session_export as se
from agentstore.storage.factory import get_file_storage


@pytest.fixture
def storage(tmp_path):
    return get_file_storage(backend="local", storage_path=str(tmp_path / "sync"))


def _msg(mid: str, text: str, created: int = 1000) -> dict:
    info = {"id": mid, "role": "user", "time": {"created": created}}
    return {"info": info, "parts": [{"type": "text", "text": text}]}


async def _dump(storage, path: str) -> dict:
    async with storage.open(path) as f:
        return json.loads(f.read().decode("utf-8"))


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------


def test_parse_delta_key():
    assert se.parse_delta_key("00000042-m1.json") == (42, "m1")
    assert se.parse_delta_key("deltas/00000007-msg_abc.json") == (7, "msg_abc")
    assert se.parse_delta_key("garbage.txt") is None
    assert se.parse_delta_key("no-dash.json") is None
    assert se.parse_delta_key("0000000x-m.json") is None


def test_delta_path_sanitizes_slashes():
    assert se.delta_path("u", "s", 3, "ses_x") == "sessions/u/s/deltas/00000003-ses_x.json"
    assert "/" not in se.delta_path("u", "s", 3, "a/b").rsplit("/", 1)[-1].replace(".json", "")


def test_message_hash_canonical():
    # Same logical content in different key order -> same hash
    a = {"info": {"id": "m", "role": "user"}, "parts": []}
    b = {"parts": [], "info": {"role": "user", "id": "m"}}
    assert se.message_hash(a) == se.message_hash(b)
    assert se.message_hash(_msg("m", "x")) != se.message_hash(_msg("m", "y"))


# ------------------------------------------------------------------
# Writers
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_checkpoint_writes_export_and_meta(storage):
    export = {"info": {"id": "ses_x"}, "messages": [_msg("m1", "a"), _msg("m2", "b", 2000)]}
    await se.write_checkpoint(storage, "u", "ses_x", export, seq=5)
    assert (await _dump(storage, "sessions/u/ses_x/export.json")) == export
    assert (await _dump(storage, "sessions/u/ses_x/meta.json"))["checkpoint_seq"] == 5


@pytest.mark.asyncio
async def test_checkpoint_cleanup_removes_only_subsumed_deltas(storage):
    await se.write_deltas(storage, "u", "s", 4, [("m1", _msg("m1", "old"))])
    await se.write_deltas(storage, "u", "s", 7, [("m2", _msg("m2", "new"))])
    export = {"info": {}, "messages": [_msg("m1", "merged")]}
    await se.write_checkpoint(storage, "u", "s", export, seq=5)
    remaining = await storage.list_files("sessions/u/s/deltas", recursive=False)
    assert len(remaining) == 1  # seq 4 removed, seq 7 kept
    assert se.parse_delta_key(remaining[0])[0] == 7


@pytest.mark.asyncio
async def test_write_deltas_latest_wins_by_seq(storage):
    await se.write_deltas(storage, "u", "s", 2, [("m1", _msg("m1", "v2"))])
    await se.write_deltas(storage, "u", "s", 3, [("m1", _msg("m1", "v3"))])
    names = await storage.list_files("sessions/u/s/deltas", recursive=False)
    assert sorted(se.parse_delta_key(n)[0] for n in names) == [2, 3]


@pytest.mark.asyncio
async def test_delete_delta_by_msgid(storage):
    await se.write_deltas(storage, "u", "s", 1, [("m1", _msg("m1", "a")), ("m2", _msg("m2", "b"))])
    await se.delete_delta(storage, "u", "s", "m1")
    names = await storage.list_files("sessions/u/s/deltas", recursive=False)
    assert [se.parse_delta_key(n)[1] for n in names] == ["m2"]


# ------------------------------------------------------------------
# Assembly
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_assemble_checkpoint_only(storage):
    export = {"info": {"id": "s"}, "messages": [_msg("m1", "a")]}
    await se.write_checkpoint(storage, "u", "s", export, seq=1)
    assert await se.assemble(storage, "u", "s") == export


@pytest.mark.asyncio
async def test_assemble_delta_overlays_checkpoint(storage):
    export = {"info": {"id": "s"}, "messages": [_msg("m1", "old"), _msg("m2", "b", 2000)]}
    await se.write_checkpoint(storage, "u", "s", export, seq=1)
    # Edit m1 (delta wins, keeps checkpoint position) + brand-new m3 appended by created
    await se.write_deltas(storage, "u", "s", 2, [("m1", _msg("m1", "edited")), ("m3", _msg("m3", "c", 500))])
    assembled = await se.assemble(storage, "u", "s")
    ids = [m["info"]["id"] for m in assembled["messages"]]
    assert ids == ["m1", "m2", "m3"]  # checkpoint order kept, new id appended
    assert assembled["messages"][0]["parts"][0]["text"] == "edited"


@pytest.mark.asyncio
async def test_assemble_ignores_deltas_below_checkpoint_seq(storage):
    """Crash-window invariant: meta.checkpoint_seq outlives leftover stale deltas."""
    export = {"info": {}, "messages": [_msg("m1", "merged")]}
    await se.write_checkpoint(storage, "u", "s", export, seq=9)
    # Simulate a stale delta surviving cleanup (crash during checkpoint's delete loop)
    await se.write_deltas(storage, "u", "s", 3, [("m1", _msg("m1", "stale"))])
    assembled = await se.assemble(storage, "u", "s")
    assert assembled["messages"][0]["parts"][0]["text"] == "merged"


@pytest.mark.asyncio
async def test_assemble_without_meta_treats_all_deltas_as_new(storage):
    """Legacy checkpoint (no meta.json): every delta is newer than checkpoint_seq=-1."""
    checkpoint = {"info": {}, "messages": [_msg("m1", "a")]}
    await storage.store("sessions/u/s/export.json", json.dumps(checkpoint), overwrite=True)
    await se.write_deltas(storage, "u", "s", 1, [("m2", _msg("m2", "b", 2000))])
    assembled = await se.assemble(storage, "u", "s")
    assert [m["info"]["id"] for m in assembled["messages"]] == ["m1", "m2"]


@pytest.mark.asyncio
async def test_assemble_deltas_only_synthesizes_view(storage):
    """Checkpoint missing but deltas exist (crash after meta?) -> deltas-only view."""
    await se.write_deltas(storage, "u", "s", 1, [("m1", _msg("m1", "a")), ("m2", _msg("m2", "b", 2000))])
    assembled = await se.assemble(storage, "u", "s")
    assert [m["info"]["id"] for m in assembled["messages"]] == ["m1", "m2"]


@pytest.mark.asyncio
async def test_assemble_empty_session_returns_none(storage):
    assert await se.assemble(storage, "u", "nope") is None


@pytest.mark.asyncio
async def test_assemble_info_overlay_wins(storage):
    export = {"info": {"id": "s", "title": "old"}, "messages": [_msg("m1", "a")]}
    await se.write_checkpoint(storage, "u", "s", export, seq=1)
    await se.write_info(storage, "u", "s", {"id": "s", "title": "new"})
    assembled = await se.assemble(storage, "u", "s")
    assert assembled["info"]["title"] == "new"


@pytest.mark.asyncio
async def test_assemble_info_falls_back_to_checkpoint_info(storage):
    export = {"info": {"id": "s", "title": "cp"}, "messages": []}
    await se.write_checkpoint(storage, "u", "s", export, seq=1)
    assembled = await se.assemble(storage, "u", "s")
    assert assembled["info"]["title"] == "cp"
