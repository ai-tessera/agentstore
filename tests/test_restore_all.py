"""Restore tests: CLI calls POST /sessions/restore, server handles projectID matching + path remapping"""

import pytest
import typer

import agentstore_cli.client as client_mod
from agentstore_cli import main


class _FakeResp:
    def __init__(self, data, status_code=200):
        self._data = data
        self.status_code = status_code

    def json(self):
        return self._data


class _FakeClient:
    def __init__(self, *_a, **_kw):
        pass

    def post(self, path, json_data=None):
        if path == "/sessions/restore":
            return _FakeResp({"status": "restored", "session_id": "s1", "messages": 3})
        raise AssertionError(f"unexpected POST {path}")

    def get(self, path, **_kw):
        raise AssertionError(f"unexpected GET {path}")


def test_restore_single(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _c: "/usr/bin/opencode")
    monkeypatch.setattr(client_mod, "Client", _FakeClient)
    main.restore(session_id="s1", all_sessions=False, url=None, workdir="/proj/a")


def test_restore_all(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _c: "/usr/bin/opencode")

    class _AllClient(_FakeClient):
        def post(self, path, json_data=None):
            assert path == "/sessions/restore"
            assert json_data == {"all": True, "workdir": "/proj/a"}
            return _FakeResp({"imported": 2, "skipped_local_newer": 1, "skipped_other_project": 3, "no_backup": 0})

    monkeypatch.setattr(client_mod, "Client", _AllClient)
    main.restore(session_id=None, all_sessions=True, url=None, workdir="/proj/a")


def test_restore_skipped(monkeypatch, capsys):
    monkeypatch.setattr("shutil.which", lambda _c: "/usr/bin/opencode")

    class _SkippedClient(_FakeClient):
        def post(self, path, json_data=None):
            return _FakeResp({"status": "skipped"})

    monkeypatch.setattr(client_mod, "Client", _SkippedClient)
    main.restore(session_id="s1", all_sessions=False, url=None, workdir="/proj/a")
    assert "Skipped" in capsys.readouterr().out


def test_restore_requires_id_or_all(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _c: "/usr/bin/opencode")
    with pytest.raises(typer.Exit):
        main.restore(session_id=None, all_sessions=False, url=None, workdir=".")


def test_restore_api_error(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _c: "/usr/bin/opencode")

    class _ErrClient(_FakeClient):
        def post(self, path, json_data=None):
            raise client_mod.ApiError.from_message("服务不可用")

    monkeypatch.setattr(client_mod, "Client", _ErrClient)
    with pytest.raises(typer.Exit):
        main.restore(session_id="s1", all_sessions=False, url=None, workdir="/proj/a")


def test_restore_no_opencode(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _c: None)
    with pytest.raises(typer.Exit):
        main.restore(session_id="s1", all_sessions=False, url=None, workdir="/proj/a")


def test_restore_allows_codex_only_machine(monkeypatch):
    """codex restores are pure file placement server-side - a machine with only codex
    in PATH must pass the client gate (the server 503s precisely if the session turns
    out to need opencode/zl)"""
    monkeypatch.setattr("shutil.which", lambda c: "/usr/bin/codex" if c == "codex" else None)
    monkeypatch.setattr(client_mod, "Client", _FakeClient)
    main.restore(session_id="s1", all_sessions=False, url=None, workdir="/proj/a")


def test_restore_all_reports_no_cli(monkeypatch, capsys):
    monkeypatch.setattr("shutil.which", lambda c: "/usr/bin/codex" if c == "codex" else None)

    class _NoCliClient(_FakeClient):
        def post(self, path, json_data=None):
            return _FakeResp(
                {"imported": 1, "skipped_local_newer": 0, "skipped_other_project": 0, "no_backup": 0, "no_cli": 2}
            )

    monkeypatch.setattr(client_mod, "Client", _NoCliClient)
    main.restore(session_id=None, all_sessions=True, url=None, workdir="/proj/a")
    assert "no opencode/zl CLI" in capsys.readouterr().out
