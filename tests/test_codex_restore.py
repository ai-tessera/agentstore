"""Codex restore (file-placement) tests

Covers: remap_rollout_cwd (byte preservation except cwd), rollout_target_path
(date shard + local timestamp), line-count protection, idempotent re-restore,
API restore branch (rollout fallback after export.json 404), --all codex filtering.
"""

import json

import pytest

from agentstore.rollout import (
    remap_rollout_cwd,
    rollout_line_count,
    rollout_target_path,
    rollout_to_export,
)

SID = "01a1f44c-7dc0-7222-b657-0be96af333b0"


def _env(ordinal, type_, payload, ts="2026-11-19T14:54:04.389Z"):
    return json.dumps({"timestamp": ts, "ordinal": ordinal, "type": type_, "payload": payload}, ensure_ascii=False)


def _rollout(sid=SID, cwd="/store/blockwal"):
    lines = [
        _env(
            0,
            "session_meta",
            {"session_id": sid, "cwd": cwd, "timestamp": "2026-11-19T14:54:00.000Z", "source": "vscode"},
        ),
        _env(
            1,
            "response_item",
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "设计 WAL"}]},
            ts="2026-11-19T14:54:10.000Z",
        ),
        _env(
            2,
            "response_item",
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "建议双写"}]},
            ts="2026-11-19T14:54:20.000Z",
        ),
        _env(3, "turn_context", {"cwd": cwd}, ts="2026-11-19T14:54:30.000Z"),
    ]
    return ("\n".join(lines) + "\n").encode()


class TestRemap:
    def test_remap_rewrites_session_meta_and_turn_context_only(self):
        out = remap_rollout_cwd(_rollout(), "/new/device/dir")
        lines = [json.loads(line) for line in out.decode().splitlines()]
        assert lines[0]["payload"]["cwd"] == "/new/device/dir", "session_meta cwd remapped"
        assert lines[3]["payload"]["cwd"] == "/new/device/dir", "turn_context cwd remapped"
        # Everything else byte-preserved semantically
        assert lines[1]["payload"]["content"][0]["text"] == "设计 WAL"
        assert lines[2]["payload"]["role"] == "assistant"
        assert lines[1]["timestamp"] == "2026-11-19T14:54:10.000Z"

    def test_remap_preserves_corrupt_lines(self):
        data = _rollout() + b"{broken json\n"
        out = remap_rollout_cwd(data, "/x")
        assert b"{broken json" in out
        assert rollout_line_count(out) == 4  # 4 valid envelopes (corrupt line not counted)

    def test_export_after_remap_uses_new_cwd(self):
        out = remap_rollout_cwd(_rollout(), "/new/dir")
        export = rollout_to_export(out)
        assert export["info"]["directory"] == "/new/dir"


class TestTargetPath:
    def test_date_shard_and_timestamp(self):
        path = rollout_target_path("/home/u/.codex", SID, _rollout())
        assert path.startswith("/home/u/.codex/sessions/2026/11/19/rollout-2026-11-19T")
        assert path.endswith(f"-{SID}.jsonl")

    def test_missing_meta_falls_back(self):
        p = rollout_target_path(
            "/h", SID, b'{"timestamp":"2026-11-19T14:00:00.000Z","type":"event_msg","payload":{}}\n'
        )
        assert "/2026/11/19/" in p


class TestLineCount:
    def test_counts_valid_envelopes(self):
        assert rollout_line_count(_rollout()) == 4
        assert rollout_line_count(b"{bad\n") == 0


class TestApiRestore:
    def test_restore_rollout_branch(self, tmp_path, monkeypatch):
        """rollout backup → file placed into codex_home shard with remapped cwd;
        second restore with same backup → skipped (idempotent)"""
        import api_server

        data = _rollout()

        class FakeSync:
            async def read_session_export(self, sid):
                return None

            async def read_session_rollout(self, sid):
                return data if sid == SID else None

            def resolve_project_id(self, d):
                return None

        monkeypatch.setattr(api_server, "_sync_service", FakeSync())
        codex_home = tmp_path / "codex_home"
        sessions_dir = codex_home / "sessions"
        sessions_dir.mkdir(parents=True)

        from pathlib import Path

        monkeypatch.setattr(Path, "home", staticmethod(lambda: codex_home))

        result = api_server._restore_codex_rollout(data, SID, "/work/agentstore")
        assert result["status"] == "restored"
        assert result["source_agent"] == "codex"
        placed = Path(result["path"])
        assert placed.exists()
        lines = [json.loads(line) for line in placed.read_bytes().decode().splitlines()]
        assert lines[0]["payload"]["cwd"] == "/work/agentstore", "cwd remapped to target dir"
        # idempotent: same backup again → skipped (equal line count)
        result2 = api_server._restore_codex_rollout(data, SID, "/work/agentstore")
        assert result2["status"] == "skipped"
        # local grew (append a line) → older backup stays skipped (local newer protection)
        with placed.open("a", encoding="utf-8") as fh:
            fh.write(_env(9, "event_msg", {}) + "\n")
        result3 = api_server._restore_codex_rollout(data, SID, "/work/agentstore")
        assert result3["status"] == "skipped"

    def test_404_when_no_backup(self, monkeypatch):
        import api_server

        class FakeSync:
            async def read_session_export(self, sid):
                return None

            async def read_session_rollout(self, sid):
                return None

            def resolve_project_id(self, d):
                return None

        monkeypatch.setattr(api_server, "_sync_service", FakeSync())
        import anyio
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            anyio.run(_call_restore)
        assert exc.value.status_code == 404

    def test_rollout_restore_needs_no_agent_cli(self, tmp_path, monkeypatch):
        """codex-only machine: rollout restore is pure file placement - must not 503
        when no opencode/zl CLI is in PATH (the old blanket gate blocked this)"""
        import shutil

        import anyio

        import api_server

        data = _rollout()

        class FakeSync:
            async def read_session_export(self, sid):
                return None

            async def read_session_rollout(self, sid):
                return data if sid == SID else None

            def resolve_project_id(self, d):
                return None

        monkeypatch.setattr(api_server, "_sync_service", FakeSync())
        monkeypatch.setattr(shutil, "which", lambda _c: None)  # no agent CLI at all
        from pathlib import Path

        monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

        resp = anyio.run(_call_restore_sid, SID)
        body = json.loads(resp.body)
        assert body["status"] == "restored"
        assert body["source_agent"] == "codex"
        assert Path(body["path"]).exists()

    def test_batch_counts_no_cli_separately(self, tmp_path, monkeypatch):
        """codex-only machine, --all: codex rollouts restore fine, opencode/zl exports are
        counted as no_cli (not silently dropped, not conflated with local-newer protection)"""
        import shutil

        import anyio

        import api_server

        data = _rollout()

        class FakeSync:
            async def list_synced_sessions(self):
                return [
                    {"session_id": SID, "source_agent": "codex", "directory": "/work/agentstore", "lines": 4},
                    {
                        "session_id": "ses_zz",
                        "source_agent": "opencode",
                        "directory": "/work/agentstore",
                        "messages": 5,
                    },
                ]

            async def read_session_export(self, sid):
                return None

            async def read_session_rollout(self, sid):
                return data if sid == SID else None

            def resolve_project_id(self, d):
                return None

        monkeypatch.setattr(api_server, "_sync_service", FakeSync())
        monkeypatch.setattr(shutil, "which", lambda _c: None)
        from pathlib import Path

        monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

        resp = anyio.run(_call_restore_all)
        body = json.loads(resp.body)
        assert body["imported"] == 1, "codex rollout restored without any CLI"
        assert body["no_cli"] == 1, "opencode export counted as no_cli"

    def test_export_restore_still_503_without_cli(self, monkeypatch):
        """opencode/zl exports genuinely need a CLI for import - keep the 503, now at
        the point of use (after the backup is known to be an export, not a rollout)"""
        import shutil

        import anyio
        from fastapi import HTTPException

        import api_server

        class FakeSync:
            async def read_session_export(self, sid):
                return {"info": {"source_agent": "opencode"}, "messages": [{"info": {"id": "m1"}}]}

            async def read_session_rollout(self, sid):
                return None

            def resolve_project_id(self, d):
                return None

        monkeypatch.setattr(api_server, "_sync_service", FakeSync())
        monkeypatch.setattr(shutil, "which", lambda _c: None)
        with pytest.raises(HTTPException) as exc:
            anyio.run(_call_restore_sid, "ses_x")
        assert exc.value.status_code == 503
        assert "opencode" in exc.value.detail


async def _call_restore_sid(sid):
    import api_server

    class R:
        async def json(self):
            return {"session_id": sid, "workdir": "/work/agentstore"}

    return await api_server.restore_session(R())


async def _call_restore_all():
    import api_server

    class R:
        async def json(self):
            return {"all": True, "workdir": "/work/agentstore"}

    return await api_server.restore_session(R())


async def _call_restore():
    import api_server

    class R:
        async def json(self):
            return {"session_id": "nope", "workdir": "/tmp"}

    await api_server.restore_session(R())
