"""agentstore import codex command tests (parser + preview/--write/idempotent)"""

import json

import pytest
from typer.testing import CliRunner

from agentstore_cli.commands import codex_importer
from agentstore_cli.main import app

runner = CliRunner()

SID = "01a1f44c-7dc0-7222-b657-0be96af333b0"


def _env_line(ordinal, type_, payload, ts="2026-11-19T14:54:04.389Z"):
    return json.dumps({"timestamp": ts, "ordinal": ordinal, "type": type_, "payload": payload}, ensure_ascii=False)


def _rollout_file(tmp_path, sid=SID, messages=None, with_meta=True, extra_lines=None):
    """Build a minimal real-format rollout file"""
    lines = []
    if with_meta:
        lines.append(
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
        )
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
    lines.extend(extra_lines or [])
    p = tmp_path / "2026/11/19" / f"rollout-2026-11-19T22-53-36-{sid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


class TestParseRollout:
    def test_extracts_user_assistant_only(self, tmp_path):
        """developer context, reasoning, function_call skipped; user/assistant text kept"""
        f = _rollout_file(
            tmp_path,
            messages=[
                ("developer", "skills instructions should be skipped"),
                ("user", "解释 blockwal 的设计"),
                ("assistant", "blockwal 是裸盘 WAL"),
            ],
            extra_lines=[
                _env_line(9, "response_item", {"type": "reasoning", "content": []}),
                _env_line(10, "response_item", {"type": "function_call", "name": "shell", "arguments": "{}"}),
                _env_line(11, "response_item", {"type": "function_call_output", "output": "ok"}),
                _env_line(12, "event_msg", {"kind": "noise"}),
            ],
        )
        r = codex_importer._parse_rollout(f)
        assert r["session_id"] == SID
        assert r["cwd"] == "/store/blockwal"
        assert r["source"] == "vscode"
        assert [m["role"] for m in r["messages"]] == ["user", "assistant"]
        assert "skills instructions" not in str(r["messages"])
        assert r["tool_calls"] == 2  # function_call + function_call_output counted
        assert r["created"] == pytest.approx(1795100040.0, abs=1)  # meta timestamp epoch
        assert r["updated"] is not None and r["updated"] >= r["created"]

    def test_no_session_meta_returns_none(self, tmp_path):
        f = _rollout_file(tmp_path, with_meta=False, messages=[("user", "orphan")])
        assert codex_importer._parse_rollout(f) is None

    def test_malformed_lines_skipped(self, tmp_path):
        f = _rollout_file(tmp_path, messages=[("user", "good line")])
        with f.open("a", encoding="utf-8") as fh:
            fh.write("{not json\n\n")
            fh.write(json.dumps({"no_timestamp": True}) + "\n")
        r = codex_importer._parse_rollout(f)
        assert [m["content"] for m in r["messages"]] == ["good line"]

    def test_environment_context_stripped(self, tmp_path):
        """codex injects <environment_context> scaffolding into user turns — strip it;
        a message containing ONLY the block is dropped entirely"""
        f = _rollout_file(
            tmp_path,
            messages=[
                ("user", "<environment_context>\n  <cwd>/store/blockwal</cwd>\n</environment_context>"),
                ("user", "真正的用户输入"),
            ],
        )
        r = codex_importer._parse_rollout(f)
        assert len(r["messages"]) == 1, "env-context-only message must be dropped"
        assert r["messages"][0]["content"] == "真正的用户输入"

    def test_agents_md_envelope_dropped(self, tmp_path):
        """codex prepends the project AGENTS.md as the first user message
        ("# AGENTS.md instructions\n\n<INSTRUCTIONS>…") — static file content, must not
        become a conversation message (it anchored session titles to junk, 2026-11-20)"""
        f = _rollout_file(
            tmp_path,
            messages=[
                (
                    "user",
                    "# AGENTS.md instructions\n\n<INSTRUCTIONS>\n"
                    "<!-- agentstore:begin -->\nmemories\n<!-- agentstore:end -->\n</INSTRUCTIONS>",
                ),
                ("user", "真正的问题"),
                ("assistant", "回答"),
            ],
        )
        r = codex_importer._parse_rollout(f)
        assert [m["content"] for m in r["messages"]] == ["真正的问题", "回答"]

    def test_tool_only_session_empty_messages(self, tmp_path):
        f = _rollout_file(
            tmp_path,
            messages=[],
            extra_lines=[
                _env_line(1, "response_item", {"type": "function_call", "name": "shell", "arguments": "{}"}),
            ],
        )
        r = codex_importer._parse_rollout(f)
        assert r["messages"] == []
        assert r["tool_calls"] == 1


@pytest.fixture
def mock_agentstore(monkeypatch):
    """Capture Client.post calls to agentstore"""
    posted = []

    class FakeResp:
        status_code = 200

        def json(self):
            return {"memories_created": 2}

    class FakeClient:
        def __init__(self, url=None, timeout=None):
            pass

        def post(self, path, json=None):
            posted.append((path, json))
            return FakeResp()

    monkeypatch.setattr(codex_importer, "Client", FakeClient)
    return posted


class TestImportCommand:
    def test_preview_lists_pending(self, tmp_path, monkeypatch):
        _rollout_file(tmp_path, messages=[("user", "hello")])
        monkeypatch.setattr(codex_importer, "STATE_FILE", tmp_path / "state.json")
        result = runner.invoke(app, ["import", "codex", "--sessions-dir", str(tmp_path)])
        assert result.exit_code == 0
        assert "01a1f44c" in result.stdout  # SID wrapped across table columns
        assert "pending import" in result.stdout

    def test_write_posts_chunks_with_codex_source(self, tmp_path, monkeypatch, mock_agentstore):
        _rollout_file(tmp_path, messages=[("user", "你好"), ("assistant", "你好！")])
        monkeypatch.setattr(codex_importer, "STATE_FILE", tmp_path / "state.json")
        result = runner.invoke(app, ["import", "codex", "--sessions-dir", str(tmp_path), "--write", "--delay", "0"])
        assert result.exit_code == 0, result.stdout
        assert len(mock_agentstore) == 1
        path, body = mock_agentstore[0]
        assert path == f"/sessions/{SID}/messages"
        assert body["metadata"] == {"source": "codex", "directory": "/store/blockwal"}, (
            "metadata.source must anchor agent=codex (W5a); directory feeds scene derivation (W5b)"
        )
        assert body["session_created_at"] == pytest.approx(1795100040.0, abs=1)
        assert body["session_updated_at"] >= body["session_created_at"]
        assert [m["role"] for m in body["messages"]] == ["user", "assistant"]

    def test_idempotent_skip_and_force(self, tmp_path, monkeypatch, mock_agentstore):
        _rollout_file(tmp_path, messages=[("user", "hi")])
        state = tmp_path / "state.json"
        monkeypatch.setattr(codex_importer, "STATE_FILE", state)
        r1 = runner.invoke(app, ["import", "codex", "--sessions-dir", str(tmp_path), "--write", "--delay", "0"])
        assert r1.exit_code == 0
        assert len(mock_agentstore) == 1
        r2 = runner.invoke(app, ["import", "codex", "--sessions-dir", str(tmp_path), "--write", "--delay", "0"])
        assert "already imported" in r2.stdout
        assert len(mock_agentstore) == 1, "second run must not post again"
        r3 = runner.invoke(
            app, ["import", "codex", "--sessions-dir", str(tmp_path), "--write", "--force", "--delay", "0"]
        )
        assert r3.exit_code == 0
        assert len(mock_agentstore) == 2, "--force re-imports"

    def test_empty_session_skipped_not_failed(self, tmp_path, monkeypatch, mock_agentstore):
        _rollout_file(tmp_path, messages=[])
        monkeypatch.setattr(codex_importer, "STATE_FILE", tmp_path / "state.json")
        result = runner.invoke(app, ["import", "codex", "--sessions-dir", str(tmp_path), "--write", "--delay", "0"])
        assert result.exit_code == 0
        assert "no text messages" in result.stdout
        assert len(mock_agentstore) == 0

    def test_missing_dir_exit_1(self, tmp_path):
        result = runner.invoke(app, ["import", "codex", "--sessions-dir", str(tmp_path / "nope")])
        assert result.exit_code == 1
