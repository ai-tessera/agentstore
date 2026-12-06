"""list_sessions read-path fallback chain: meta.json -> info.json -> export.json.

#7+ writes a KB-scale sessions/{uid}/{sid}/info.json every sync round; the read
side must prefer it over the MB-scale export.json, while legacy sessions without
info.json still resolve from export.json["info"] (and len(messages) when
messageCount is absent).
"""

import json

import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.storage.factory import get_file_storage


def _svc(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""
identity:
  user_id: default
storage:
  backend: local
  local:
    path: {tmp_path}/store
vector_store:
  provider: qdrant
  qdrant:
    path: {tmp_path}/qdrant
llm:
  provider: openai
  config:
    model: t
    api_key: t
embedder:
  provider: fastembed
  config:
    model: t
"""
    )
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    svc._storage = get_file_storage(backend="local", storage_path=str(tmp_path / "store"))
    return svc


async def _put(svc, path: str, payload: dict) -> None:
    await svc._storage.store(path, json.dumps(payload, ensure_ascii=False))


@pytest.mark.asyncio
async def test_info_json_preferred_over_export(tmp_path):
    """sessions-only entry: KB-scale info.json wins over the MB-scale export.json"""
    svc = _svc(tmp_path)
    sid = "ses_info_pref"
    info = {
        "id": sid,
        "title": "from-info-json",
        "messageCount": 7,
        "time": {"created": 1700000000000, "updated": 1700001000000},
        "source_agent": "opencode",
    }
    export = {"info": {**info, "title": "from-export"}, "messages": [{"info": {}, "parts": []}]}
    await _put(svc, f"sessions/default/{sid}/info.json", info)
    await _put(svc, f"sessions/default/{sid}/export.json", export)

    sessions = await svc.list_sessions("default")
    s = next(x for x in sessions if x["session_id"] == sid)
    assert s["title"] == "from-info-json", "info.json must take precedence over export.json"
    assert s["message_count"] == 7
    assert s["created_at"] == 1700000000.0, "ms timestamps normalized to seconds"
    assert s["updated_at"] == 1700001000.0
    assert s["agent"] == "opencode"


@pytest.mark.asyncio
async def test_export_fallback_when_info_missing(tmp_path):
    """legacy session without info.json still resolves from export.json info field"""
    svc = _svc(tmp_path)
    sid = "ses_legacy_export"
    export = {
        "info": {
            "id": sid,
            "title": "legacy-title",
            "messageCount": 3,
            "time": {"created": 1700000000000, "updated": 1700002000000},
            "source_agent": "zl",
        },
        "messages": [{"info": {}, "parts": []}],
    }
    await _put(svc, f"sessions/default/{sid}/export.json", export)

    sessions = await svc.list_sessions("default")
    s = next(x for x in sessions if x["session_id"] == sid)
    assert s["title"] == "legacy-title"
    assert s["message_count"] == 3
    assert s["created_at"] == 1700000000.0
    assert s["updated_at"] == 1700002000.0
    assert s["agent"] == "zl"


@pytest.mark.asyncio
async def test_partial_info_json_still_reads_export_for_count(tmp_path):
    """info.json without messageCount: title from info.json, count from len(messages)"""
    svc = _svc(tmp_path)
    sid = "ses_partial_info"
    await _put(svc, f"sessions/default/{sid}/info.json", {"id": sid, "title": "partial"})
    await _put(
        svc,
        f"sessions/default/{sid}/export.json",
        {"info": {"id": sid}, "messages": [{"info": {}}, {"info": {}}, {"info": {}}]},
    )

    sessions = await svc.list_sessions("default")
    s = next(x for x in sessions if x["session_id"] == sid)
    assert s["title"] == "partial", "present fields keep the info.json value"
    assert s["message_count"] == 3, "missing messageCount falls back to len(export messages)"


@pytest.mark.asyncio
async def test_backup_title_authority_over_recall_meta(tmp_path):
    """recall meta.json with all fields: the backup title wins (authority), other
    recall fields (message_count/agent/timestamps) are preserved"""
    svc = _svc(tmp_path)
    sid = "ses_meta_full"
    meta = {
        "title": "meta-title",
        "message_count": 5,
        "created_at": 1700000000.0,
        "updated_at": 1700003000.0,
        "agent": "codex",
    }
    await _put(svc, f"recall/default/{sid}/meta.json", meta)
    # recall-side sessions are discovered via messages.json; meta.json alone is invisible
    await _put(svc, f"recall/default/{sid}/messages.json", {"messages": []})
    await _put(svc, f"sessions/default/{sid}/info.json", {"id": sid, "title": "info-title"})

    sessions = await svc.list_sessions("default")
    s = next(x for x in sessions if x["session_id"] == sid)
    assert s["title"] == "info-title", "backup title has authority over the recall-derived one"
    assert s["message_count"] == 5
    assert s["agent"] == "codex"


@pytest.mark.asyncio
async def test_recall_noise_title_replaced_by_backup(tmp_path):
    """regression: recall title derived from a pasted terminal fragment (sticky event
    noise) must be replaced by the sync-side info.json title; fields absent from the
    backup still come from recall meta"""
    svc = _svc(tmp_path)
    sid = "ses_noise_title"
    meta = {
        "title": "Session   My Main Task\n  Continue  opencode -s ses_other...",
        "created_at": 1762071349.66,
        "updated_at": 1762071556.847,
        "agent": "opencode",
    }
    await _put(svc, f"recall/default/{sid}/meta.json", meta)
    await _put(svc, f"recall/default/{sid}/messages.json", {"messages": []})
    info = {"id": sid, "title": "debugging the args error"}
    await _put(svc, f"sessions/default/{sid}/info.json", info)
    await _put(svc, f"sessions/default/{sid}/export.json", {"info": info, "messages": [{}] * 39})

    sessions = await svc.list_sessions("default")
    s = next(x for x in sessions if x["session_id"] == sid)
    assert s["title"] == "debugging the args error"
    assert s["agent"] == "opencode"
    assert s["created_at"] == 1762071349.66, "recall timestamp preserved when backup omits it"
