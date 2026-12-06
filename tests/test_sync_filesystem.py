"""Filesystem sync target + rollout read-side normalization tests

Covers: sync targets config parsing (mixed api/filesystem), filesystem poll
(cursor diff, verbatim upload), _read_export rollout branch (tool markers,
env-context strip), list_sessions rollout fallback.
"""

import json

import pytest

from agentstore.consolidation_service import ConsolidationService
from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.rollout import read_rollout_meta, rollout_to_export
from agentstore.storage.factory import get_file_storage
from agentstore.sync_service import SyncService

SID = "01a1f44c-7dc0-7222-b657-0be96af333b0"


def _env_line(ordinal, type_, payload, ts="2026-11-19T14:54:04.389Z"):
    return json.dumps({"timestamp": ts, "ordinal": ordinal, "type": type_, "payload": payload}, ensure_ascii=False)


def _rollout_bytes(sid=SID, messages=None, extra=None):
    lines = [
        _env_line(
            0,
            "session_meta",
            {
                "session_id": sid,
                "cwd": "/store/blockwal",
                "timestamp": "2026-11-19T14:54:00.000Z",
                "source": "vscode",
                "cli_version": "0.170.0",
            },
        )
    ]
    for i, (role, text) in enumerate(messages or [], 1):
        ctype = "input_text" if role in ("user", "developer") else "output_text"
        lines.append(
            _env_line(
                i,
                "response_item",
                {"type": "message", "id": f"msg_{i}", "role": role, "content": [{"type": ctype, "text": text}]},
                ts=f"2026-11-19T14:5{4 + i}:00.000Z",
            )
        )
    lines.extend(extra or [])
    return ("\n".join(lines) + "\n").encode()


def _fixture_rollout(tmp_path, sid=SID, messages=None, extra=None):
    p = tmp_path / "2026/11/19" / f"rollout-2026-11-19T22-53-36-{sid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(_rollout_bytes(sid, messages, extra))
    return p


_MSGS = [
    ("developer", "skills instructions"),
    ("user", "<environment_context>\n<cwd>/store/blockwal</cwd>\n</environment_context>"),
    ("user", "解释 blockwal 设计"),
    ("assistant", "blockwal 是裸盘 WAL"),
]
_TOOL_EXTRA = [
    _env_line(9, "response_item", {"type": "function_call", "name": "shell", "arguments": '{"cmd":"ls"}'}),
    _env_line(10, "response_item", {"type": "function_call_output", "output": "file.txt"}),
    _env_line(11, "response_item", {"type": "reasoning", "content": []}),
]


class TestRolloutParser:
    def test_meta(self):
        meta = read_rollout_meta(_rollout_bytes(messages=_MSGS))
        assert meta["session_id"] == SID
        assert meta["cwd"] == "/store/blockwal"
        assert meta["source"] == "vscode"
        assert meta["created"] is not None and meta["updated"] >= meta["created"]
        assert meta["lines"] > 0

    def test_export_tool_markers_and_env_strip(self):
        export = rollout_to_export(_rollout_bytes(messages=_MSGS, extra=_TOOL_EXTRA))
        assert export["info"]["directory"] == "/store/blockwal"
        assert export["info"]["source_agent"] == "codex"
        assert export["info"]["time"]["created"] == 1795100040000
        texts = [p["text"] for m in export["messages"] for p in m["parts"] if p["type"] == "text"]
        assert texts == ["解释 blockwal 设计", "blockwal 是裸盘 WAL"], (
            "developer skipped, env-context-only dropped, real content kept"
        )
        tools = [p for m in export["messages"] for p in m["parts"] if p["type"] == "tool"]
        assert len(tools) == 1
        assert tools[0]["tool"] == "shell"
        assert tools[0]["state"]["output"] == "file.txt", "call_output must attach to the call's tool part"

    def test_no_meta_returns_none(self):
        assert rollout_to_export(b'{"timestamp":"x","type":"event_msg","payload":{}}\n') is None
        assert read_rollout_meta(b'{"timestamp":"x","type":"event_msg","payload":{}}\n') is None


class TestSyncFilesystemTarget:
    def _svc(self, tmp_path):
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
sync:
  enabled: true
  targets:
    - type: filesystem
      agent: codex
      path: {tmp_path}/sessions
"""
        )
        cfg = AgentStoreConfig(str(cfg_path))
        storage = get_file_storage(backend="local", storage_path=str(tmp_path / "store"))
        return cfg, SyncService(cfg, storage, "default")

    @pytest.mark.asyncio
    async def test_config_parsing(self, tmp_path):
        cfg, svc = self._svc(tmp_path)
        targets = svc._targets
        assert targets == [{"type": "filesystem", "path": f"{tmp_path}/sessions", "directory": "", "agent": "codex"}]

    @pytest.mark.asyncio
    async def test_poll_uploads_verbatim_and_cursor_diff(self, tmp_path):
        cfg, svc = self._svc(tmp_path)
        f = _fixture_rollout(tmp_path / "sessions", messages=_MSGS, extra=_TOOL_EXTRA)
        stats = await svc.poll_once()
        assert stats["synced"] == 1 and not stats["errors"]
        # verbatim bytes on S3
        async with svc._storage.open(f"sessions/default/{SID}/rollout.jsonl") as fh:
            assert fh.read() == f.read_bytes(), "upload must be byte-identical (restore via byte-copy)"
        async with svc._storage.open("sync/cursor.json") as cf:
            cursor = json.loads(cf.read().decode("utf-8"))
        entry = cursor[SID]
        assert entry["directory"] == "/store/blockwal"
        assert entry["source_agent"] == "codex"
        assert entry["size"] == f.stat().st_size
        # second poll: unchanged mtime+size → skipped, no re-upload
        stats2 = await svc.poll_once()
        assert stats2["synced"] == 0 and stats2["skipped"] == 1
        # append a line (simulates session continuing) → re-upload
        with f.open("a", encoding="utf-8") as fh:
            fh.write(
                _env_line(
                    99,
                    "response_item",
                    {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "追加"}]},
                )
                + "\n"
            )
        stats3 = await svc.poll_once()
        assert stats3["synced"] == 1

    @pytest.mark.asyncio
    async def test_poll_skips_broken_file(self, tmp_path):
        cfg, svc = self._svc(tmp_path)
        _fixture_rollout(tmp_path / "sessions", messages=None, extra=None).write_bytes(
            b'{"timestamp":"x","type":"event_msg","payload":{}}\n'
        )
        stats = await svc.poll_once()
        assert stats["synced"] == 0 and stats["skipped"] == 1

    @pytest.mark.asyncio
    async def test_read_export_rollout_branch(self, tmp_path, monkeypatch):
        """consolidation._read_export: no export.json + no recall → rollout synthesis with tool parts"""
        cfg, svc_sync = self._svc(tmp_path)
        _fixture_rollout(tmp_path / "sessions", messages=_MSGS, extra=_TOOL_EXTRA)
        await svc_sync.poll_once()
        svc = MemoryService(cfg)
        monkeypatch.setattr(svc, "_storage", svc_sync._storage)
        cons = ConsolidationService(cfg, svc)
        export = await cons._read_export(SID)
        assert export is not None
        assert export["info"]["directory"] == "/store/blockwal"
        part_types = [p["type"] for m in export["messages"] for p in m["parts"]]
        assert "tool" in part_types, "function_call must surface as tool part (episode fidelity)"

    @pytest.mark.asyncio
    async def test_subagent_and_parent_no_collision(self, tmp_path):
        """Regression: codex subagent rollout's meta.session_id = PARENT thread id —
        identity must be the filename uuid so parent and subagent files map to distinct
        keys (else they overwrite each other and ping-pong every cycle)"""
        cfg, svc = self._svc(tmp_path)
        parent_sid = SID
        sub_sid = "01a1f7b4-f852-7263-ab41-1498e611eb6d"
        # Parent file: meta.session_id == filename
        _fixture_rollout(tmp_path / "sessions", sid=parent_sid, messages=[("user", "parent content")])
        # Subagent file: filename has own uuid, but meta carries PARENT thread id
        sub_path = tmp_path / "sessions/2026/11/19" / f"rollout-2026-11-19T22-55-00-{sub_sid}.jsonl"
        sub_path.parent.mkdir(parents=True, exist_ok=True)
        sub_meta = {
            "session_id": parent_sid,  # parent thread id — the collision trigger
            "cwd": "/tmp",
            "timestamp": "2026-11-19T14:55:00.000Z",
            "source": {"subagent": {"other": "guardian"}},
        }
        sub_lines = [
            json.dumps(
                {"timestamp": "2026-11-19T14:55:00.000Z", "ordinal": 0, "type": "session_meta", "payload": sub_meta}
            ),
            json.dumps(
                {
                    "timestamp": "2026-11-19T14:55:30.000Z",
                    "ordinal": 1,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "subagent work"}],
                    },
                }
            ),
        ]
        sub_path.write_text("\n".join(sub_lines) + "\n", encoding="utf-8")
        stats = await svc.poll_once()
        assert stats["synced"] == 2
        # Both stored under DISTINCT filename-derived keys
        async with svc._storage.open(f"sessions/default/{parent_sid}/rollout.jsonl") as fh:
            assert b"parent content" in fh.read()
        async with svc._storage.open(f"sessions/default/{sub_sid}/rollout.jsonl") as fh:
            assert b"subagent work" in fh.read()
        # Second cycle: fully converged, nothing re-uploads (no ping-pong)
        stats2 = await svc.poll_once()
        assert stats2["synced"] == 0
        assert stats2["skipped"] == 2

    @pytest.mark.asyncio
    async def test_pending_sessions_merges_multi_cursors(self, tmp_path, monkeypatch):
        """consolidation sees filesystem-target sessions (sync/cursor-2.json) via merged cursor scan"""
        cfg, svc_sync = self._svc(tmp_path)
        _fixture_rollout(tmp_path / "sessions", messages=_MSGS)
        await svc_sync.poll_once()
        svc = MemoryService(cfg)
        monkeypatch.setattr(svc, "_storage", svc_sync._storage)
        cons = ConsolidationService(cfg, svc)
        pending = await cons._pending_sessions(state={})
        assert any(sid == SID for sid, _ in pending), "filesystem-target session must be consolidation-visible"

    @pytest.mark.asyncio
    async def test_list_sessions_rollout_fallback(self, tmp_path, monkeypatch):
        """rollout-only session appears in list with title/agent/timestamps from session_meta"""
        cfg, svc_sync = self._svc(tmp_path)
        _fixture_rollout(tmp_path / "sessions", messages=_MSGS)
        await svc_sync.poll_once()
        svc = MemoryService(cfg)
        monkeypatch.setattr(svc, "_storage", svc_sync._storage)
        sessions = await svc.list_sessions("default")
        s = next(x for x in sessions if x["session_id"] == SID)
        assert s["agent"] == "codex"
        assert s["title"] == "解释 blockwal 设计", "title = first real user text (env-context stripped)"
        assert s["created_at"] is not None and s["updated_at"] >= s["created_at"]
        assert s["message_count"] == 2
