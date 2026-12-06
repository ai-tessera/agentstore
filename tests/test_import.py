"""agentstore import opencode command tests (preview/--write/idempotent/force)"""

import json

import pytest
from typer.testing import CliRunner

from agentstore_cli.main import app

runner = CliRunner()

SESSIONS = [
    {"id": "ses_1", "title": "会话一", "time": {"created": 1, "updated": 100}},
    {"id": "ses_2", "title": "会话二", "time": {"created": 1, "updated": 200}},
    {"id": "ses_3", "title": "空会话", "time": {"created": 1, "updated": 300}},
]

MESSAGES = {
    "ses_1": [
        {"info": {"role": "user"}, "parts": [{"type": "text", "text": "我叫张三"}]},
        {"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "你好张三"}]},
    ],
    "ses_2": [
        {"info": {"role": "user"}, "parts": [{"type": "text", "text": "用 pnpm"}]},
        {"info": {"role": "system"}, "parts": [{"type": "text", "text": "系统消息应跳过"}]},
    ],
    "ses_3": [],
}


@pytest.fixture
def mock_http(monkeypatch):
    """mock httpx.get (opencode serve) and agentstore Client.post"""
    posted = []

    def fake_get(url, params=None, timeout=None):
        class R:
            def raise_for_status(self):
                pass

            def json(self):
                if url.endswith("/session"):
                    return SESSIONS
                sid = url.split("/session/")[1].split("/message")[0]
                return MESSAGES.get(sid, [])

        return R()

    monkeypatch.setattr("agentstore_cli.commands.importer.httpx.get", fake_get)

    class FakeClient:
        def __init__(self, url=None, timeout=30.0):
            pass

        def post(self, path, json=None):
            posted.append((path, json))

            class R:
                status_code = 200

                def json(self):
                    return {"memories_created": 2, "session_id": "x", "session_path": "s3://x"}

            return R()

        def get(self, path, **params):
            raise NotImplementedError

        def delete(self, path, **params):
            raise NotImplementedError

        def close(self):
            pass

    monkeypatch.setattr("agentstore_cli.commands.importer.Client", FakeClient)
    return posted


@pytest.fixture
def state_home(tmp_path, monkeypatch):
    state_file = tmp_path / "import-state.json"
    monkeypatch.setattr("agentstore_cli.commands.importer.STATE_FILE", state_file)
    return state_file


class TestImportPreview:
    def test_preview_no_write(self, mock_http, state_home):
        result = runner.invoke(app, ["import", "opencode", "-d", "/proj"])
        assert result.exit_code == 0
        assert "Import plan" in result.output
        assert "3 pending import" in result.output
        assert not state_home.exists()
        assert len(mock_http) == 0  # no actual imports


class TestImportWrite:
    def test_write_imports_and_records_state(self, mock_http, state_home):
        result = runner.invoke(app, ["import", "opencode", "-d", "/proj", "--write", "--delay", "0"])
        assert result.exit_code == 0
        # ses_1/ses_2 imported, ses_3 no messages skipped; order: newest first (ses_2 higher updated first)
        paths = [p for p, _ in mock_http]
        assert paths == ["/sessions/ses_2/messages", "/sessions/ses_1/messages"]
        # message conversion correct (role filtering + text parts extraction)
        ses2_msgs = mock_http[0][1]["messages"]
        assert ses2_msgs == [{"role": "user", "content": "用 pnpm"}]
        ses1_msgs = mock_http[1][1]["messages"]
        assert ses1_msgs == [
            {"role": "user", "content": "我叫张三"},
            {"role": "assistant", "content": "你好张三"},
        ]
        # state file
        state = json.loads(state_home.read_text())
        assert "ses_1" in state and "ses_2" in state and "ses_3" not in state

    def test_write_idempotent_skip_imported(self, mock_http, state_home):
        runner.invoke(app, ["import", "opencode", "-d", "/proj", "--write", "--delay", "0"])
        mock_http.clear()
        runner.invoke(app, ["import", "opencode", "-d", "/proj", "--write", "--delay", "0"])
        # idempotent skip: already imported sessions not written again (ses_3 no messages is not "unimported", will still be attempted)
        paths = [p for p, _ in mock_http]
        assert "/sessions/ses_1/messages" not in paths
        assert "/sessions/ses_2/messages" not in paths

    def test_write_force_reimports(self, mock_http, state_home):
        runner.invoke(app, ["import", "opencode", "-d", "/proj", "--write", "--delay", "0"])
        mock_http.clear()
        runner.invoke(app, ["import", "opencode", "-d", "/proj", "--write", "--force", "--delay", "0"])
        assert len(mock_http) == 2

    def test_write_limit_newest_first(self, mock_http, state_home):
        result = runner.invoke(app, ["import", "opencode", "-d", "/proj", "--write", "--limit", "1", "--delay", "0"])
        assert result.exit_code == 0
        # highest updated is ses_3 (no messages, skipped) — limit takes newest first
        assert len(mock_http) == 0 or mock_http[0][0] == "/sessions/ses_3/messages"


def _fake_httpx_get_factory(captured_dirs):
    """Simulate opencode serve: /project two projects + respective session lists"""

    def _get(url, **kw):
        params = kw.get("params") or {}
        if url.endswith("/project"):
            return type(
                "R",
                (),
                {
                    "status_code": 200,
                    "raise_for_status": lambda self: None,
                    "json": lambda self: [{"worktree": "/proj/a"}, {"worktree": "/proj/b"}],
                },
            )()
        if url.endswith("/session"):
            d = params.get("directory", "")
            captured_dirs.append(d)
            sessions = {
                "a": [{"id": "ses_a1", "title": "A1", "time": {"updated": 2}}],
                "b": [{"id": "ses_b1", "title": "B1", "time": {"updated": 2}}],
            }
            key = d.rsplit("/", 1)[-1]
            return type(
                "R",
                (),
                {"status_code": 200, "raise_for_status": lambda self: None, "json": lambda self: sessions.get(key, [])},
            )()
        raise AssertionError(url)

    return _get


def test_import_all_projects_discovers_and_aggregates(monkeypatch, capsys):
    """--all-projects: /project auto-discover + per-directory summary preview"""
    from agentstore_cli.commands import importer

    captured = []
    monkeypatch.setattr(importer.httpx, "get", _fake_httpx_get_factory(captured))
    monkeypatch.setattr(importer, "_load_state", lambda agent: {})

    importer.run(
        directory=None,
        all_projects=True,
        write=False,
        force=False,
        limit=None,
        delay=0,
        opencode_url="http://x",
        url=None,
    )

    assert sorted(set(captured)) == ["/proj/a", "/proj/b"]  # both projects pulled
    out = capsys.readouterr().out
    assert "2 sessions pending import" in out


def test_import_requires_directory_or_all(monkeypatch):
    import typer

    from agentstore_cli.commands import importer

    with pytest.raises(typer.Exit):
        importer.run(
            directory=None,
            all_projects=False,
            write=False,
            force=False,
            limit=None,
            delay=0,
            opencode_url="http://x",
            url=None,
        )
