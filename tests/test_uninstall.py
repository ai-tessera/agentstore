"""agentstore uninstall tests: OpenCode reverse merge / idempotent / credential preservation & --purge / preview writes nothing"""

import json
from pathlib import Path

import pytest

from agentstore_cli.commands import uninstall


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def _setup_state(home: Path):
    """Construct installed state: runtime/plugins/config/exports/shim/pid-free"""
    state = home / ".agentstore"
    (state / "runtime" / "lib").mkdir(parents=True)
    (state / "plugins" / "opencode").mkdir(parents=True)
    (state / "config.yaml").write_text("storage: {}\n")
    (state / "exports").write_text("export X=1\n")
    (state / "agentstore.log").write_text("log\n")
    shim_dir = home / ".local" / "bin"
    shim_dir.mkdir(parents=True)
    shim = shim_dir / "agentstore"
    shim.write_text("#!/bin/sh\n")
    return state, shim


def _opencode_cfg(home: Path, extra_user_keys=True):
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "mcp": {
            "agentstore": {"type": "remote", "url": "http://127.0.0.1:9527/mcp", "enabled": True},
            "other-mcp": {"type": "local"},
        },
        "share": "disabled",
        "permission": {"external_directory": "allow", "edit": "ask"},
        "plugin": [f"file://{home}/.agentstore/plugins/opencode", "file:///other/plugin"],
        "model": "anthropic/claude",
    }
    if not extra_user_keys:
        cfg = {
            "mcp": {"agentstore": cfg["mcp"]["agentstore"]},
            "share": "disabled",
            "permission": {"external_directory": "allow"},
            "plugin": [cfg["plugin"][0]],
        }
    p = home / "proj" / "opencode.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    return p


def test_reverse_merge_preserves_user_config(fake_home):
    state, _ = _setup_state(fake_home)
    oc = _opencode_cfg(fake_home)
    existing = json.loads(oc.read_text())
    result = uninstall._reverse_merge(existing)

    assert "agentstore" not in result["mcp"]
    assert result["mcp"] == {"other-mcp": {"type": "local"}}  # user's other mcp preserved
    assert result["plugin"] == ["file:///other/plugin"]  # user's other plugins preserved
    assert "share" not in result  # our injected key removed
    assert result["permission"] == {"edit": "ask"}  # user's other permission preserved
    assert result["model"] == "anthropic/claude"  # unrelated config preserved unchanged


def test_reverse_merge_idempotent_and_cleans_empty(fake_home):
    _setup_state(fake_home)
    oc = _opencode_cfg(fake_home, extra_user_keys=False)
    once = uninstall._reverse_merge(json.loads(oc.read_text()))
    twice = uninstall._reverse_merge(once)
    assert once == twice  # idempotent
    assert "mcp" not in once  # only our block's keys removed entirely
    assert "plugin" not in once and "permission" not in once and "share" not in once


def test_uninstall_preview_writes_nothing(fake_home):
    state, shim = _setup_state(fake_home)
    oc = _opencode_cfg(fake_home)
    before = oc.read_text()
    uninstall.run(write=False, purge=False, opencode_config=str(oc))
    assert oc.read_text() == before  # preview does not modify file
    assert shim.exists() and (state / "agentstore.log").exists()


def test_uninstall_write_keeps_credentials(fake_home):
    state, shim = _setup_state(fake_home)
    oc = _opencode_cfg(fake_home)
    uninstall.run(write=True, purge=False, opencode_config=str(oc))

    assert (state / "config.yaml").exists()  # credentials preserved
    assert (state / "exports").exists()
    assert not (state / "runtime").exists()  # runtime cleaned
    assert not (state / "plugins").exists()
    assert not (state / "agentstore.log").exists()
    assert not shim.exists()  # shim removed
    restored = json.loads(oc.read_text())
    assert "agentstore" not in restored.get("mcp", {})
    assert "agentstore" not in restored.get("plugin", [])
    backups = list(oc.parent.glob("opencode.json.bak-*"))
    assert len(backups) == 1  # backed up before write


def test_uninstall_purge_removes_everything(fake_home):
    state, shim = _setup_state(fake_home)
    uninstall.run(write=True, purge=True, opencode_config=None)
    assert not state.exists()  # --purge removes even credentials
    assert not shim.exists()


def test_uninstall_rerun_idempotent(fake_home):
    _setup_state(fake_home)
    oc = _opencode_cfg(fake_home)
    uninstall.run(write=True, purge=False, opencode_config=str(oc))
    uninstall.run(write=True, purge=False, opencode_config=str(oc))  # re-run does not crash
    restored = json.loads(oc.read_text())
    assert "agentstore" not in restored.get("mcp", {})


# ---------------- pland #41: stale plugin paths + macOS launchd ----------------


def test_reverse_merge_removes_stale_plugin_paths(fake_home):
    """Stale plugin entries with a drifted home prefix (e.g. /home/hehe on macOS, written by an old
    install) must also be removed — semantic contains-match, not exact string equality (live incident
    2026-11-23: exact-match uninstall left file:///home/hehe/... behind on a /Users/hehe machine)."""
    _setup_state(fake_home)
    cfg = {
        "plugin": [
            "file:///home/hehe/.agentstore/plugins/opencode",  # stale (drifted home)
            f"file://{fake_home}/.agentstore/plugins/opencode",  # current install
            "file:///other/plugin",  # user's own — preserved
        ]
    }
    result = uninstall._reverse_merge(cfg)
    assert result["plugin"] == ["file:///other/plugin"]


def test_reverse_merge_zl_removes_stale_plugin_paths(fake_home):
    cfg = {
        "plugin": [
            "file:///home/hehe/.agentstore/plugins/zhanlu",  # stale (drifted home)
            "file:///other/plugin",  # user's own — preserved
        ]
    }
    restored = uninstall._reverse_merge_zl(cfg)
    assert restored["plugin"] == ["file:///other/plugin"]


def test_uninstall_write_removes_stale_only_plugin_entry(fake_home, monkeypatch):
    """Stale entry is the ONLY trace (no mcp block): presence detection must still see it —
    otherwise the whole config is skipped and the entry survives uninstall."""
    _setup_state(fake_home)
    p = fake_home / "proj" / "opencode.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"plugin": ["file:///home/hehe/.agentstore/plugins/opencode"], "model": "x"}, indent=2))
    monkeypatch.setattr(uninstall.daemon, "status", lambda port: {"running": False, "pid": None, "managed_by": None})
    from agentstore_cli.commands import service as svc_mod

    monkeypatch.setattr(svc_mod, "_systemd_available", lambda: False)

    uninstall.run(write=True, purge=False, opencode_config=str(p))
    restored = json.loads(p.read_text())
    assert "plugin" not in restored  # our only entry removed → empty container pruned
    assert restored["model"] == "x"


class TestUninstallLaunchd:
    """pland #41: macOS launchd-managed service — the app uninstaller must bootout + remove the plist
    itself (previously systemd-only: preview mislabeled the launchd job 'externally managed' and
    --write aborted while the LaunchAgent kept respawning the service — live incident 2026-11-23)."""

    @staticmethod
    def _mock_launchd(monkeypatch, svc_mod, fake_home):
        plist = fake_home / "Library" / "LaunchAgents" / "com.agentstore.server.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text("<plist/>")
        monkeypatch.setattr(svc_mod, "_launchd_available", lambda: True)
        monkeypatch.setattr(svc_mod, "_plist_path", lambda: plist)
        return plist

    @staticmethod
    def _mock_status(monkeypatch, running=True, pid=90715):
        monkeypatch.setattr(
            uninstall.daemon,
            "status",
            lambda port: {
                "running": running,
                "pid": pid,
                "healthy": running,
                "managed_by": "other" if running else None,
                "port": port,
                "log": "",
            },
        )

    def test_preview_shows_launchd_uninstall(self, fake_home, monkeypatch, capsys):
        from agentstore_cli.commands import service as svc_mod

        _setup_state(fake_home)
        self._mock_launchd(monkeypatch, svc_mod, fake_home)
        self._mock_status(monkeypatch)
        uninstall.run(write=False, purge=False, opencode_config=None)
        assert "LaunchAgent" in capsys.readouterr().out

    def test_write_bootouts_and_proceeds(self, fake_home, monkeypatch):
        from agentstore_cli.commands import service as svc_mod

        state, shim = _setup_state(fake_home)
        oc = _opencode_cfg(fake_home)
        self._mock_launchd(monkeypatch, svc_mod, fake_home)
        calls = {}
        monkeypatch.setattr(svc_mod, "uninstall", lambda system=False: calls.setdefault("system", system))
        self._mock_status(monkeypatch)

        uninstall.run(write=True, purge=False, opencode_config=str(oc))

        assert calls == {"system": False}  # svc.uninstall delegated exactly once (bootout + plist removal)
        assert not (state / "runtime").exists() and not shim.exists()  # full flow completed
        assert "agentstore" not in json.loads(oc.read_text()).get("mcp", {})

    def test_abort_hint_uses_launchctl_on_macos(self, fake_home, monkeypatch, capsys):
        import typer as _typer

        from agentstore_cli.commands import service as svc_mod

        _setup_state(fake_home)
        monkeypatch.setattr(svc_mod, "_launchd_available", lambda: True)
        monkeypatch.setattr(svc_mod, "_gui_domain", lambda: "gui/501")
        # no plist on disk → manager None → falls through to the external-stop path
        monkeypatch.setattr(svc_mod, "_plist_path", lambda: fake_home / "Library" / "LaunchAgents" / "x.plist")
        self._mock_status(monkeypatch, running=True, pid=None)
        monkeypatch.setattr(uninstall.daemon, "stop", lambda port=None: None)  # refuses stop

        with pytest.raises(_typer.Exit):
            uninstall.run(write=True, purge=False, opencode_config=None)
        out = " ".join(capsys.readouterr().out.split())  # rich wraps long lines at console width
        assert f"launchctl bootout gui/501/{svc_mod.LAUNCHD_LABEL}" in out


class TestUninstallServiceGate:
    """W1 service gating (F12 empirical blind spot): read_pid only reads pid file; systemd/externally
    launched services are misjudged as 'not running' — use daemon.status port health fallback;
    must abort uninstall with zero modifications if stop fails."""

    @staticmethod
    def _mock_status(monkeypatch, running, pid=None, managed_by=None):
        import agentstore_cli.commands.uninstall as u

        monkeypatch.setattr(
            u.daemon,
            "status",
            lambda port: {
                "running": running,
                "pid": pid,
                "healthy": running,
                "managed_by": managed_by,
                "port": port,
                "log": "",
            },
        )

    def test_preview_detects_external_service(self, fake_home, monkeypatch, capsys):
        """Externally managed (systemd/manually launched, no pid file) service: preview must show 'Will stop' not 'not running'"""
        _setup_state(fake_home)
        oc = _opencode_cfg(fake_home)
        self._mock_status(monkeypatch, running=True, pid=None, managed_by="other")
        uninstall.run(write=False, purge=False, opencode_config=str(oc))
        out = capsys.readouterr().out
        assert "Will stop" in out and "Externally managed" in out
        assert json.loads(oc.read_text())["mcp"]["agentstore"]  # preview zero modification

    def test_write_refuses_when_service_survives(self, fake_home, monkeypatch):
        """Service stop failure (systemd refuses) → abort uninstall, zero file/config modifications"""
        import typer as _typer

        state, shim = _setup_state(fake_home)
        oc = _opencode_cfg(fake_home)
        before = oc.read_text()
        self._mock_status(monkeypatch, running=True, pid=None, managed_by="other")
        monkeypatch.setattr(uninstall.daemon, "stop", lambda port=None: None)  # refuses stop
        with pytest.raises(_typer.Exit):
            uninstall.run(write=True, purge=False, opencode_config=str(oc))
        assert oc.read_text() == before  # config unchanged
        assert shim.exists() and (state / "runtime").exists()  # state dir unchanged

    def test_write_proceeds_after_successful_stop(self, fake_home, monkeypatch):
        """External service stopped successfully → normal uninstall flow completes"""
        state, shim = _setup_state(fake_home)
        oc = _opencode_cfg(fake_home)
        calls = {"n": 0}

        import agentstore_cli.commands.uninstall as u

        def _status(port):
            calls["n"] += 1
            running = calls["n"] == 1  # running during _gather; stopped on recheck after stop
            return {"running": running, "pid": None, "healthy": running, "managed_by": "other", "port": port, "log": ""}

        monkeypatch.setattr(u.daemon, "status", _status)
        stopped = {}
        monkeypatch.setattr(u.daemon, "stop", lambda port=None: stopped.setdefault("port", port) or 4321)
        uninstall.run(write=True, purge=False, opencode_config=str(oc))
        assert stopped["port"] is not None  # stop with port (orphan port reverse lookup enabled)
        assert not (state / "runtime").exists() and not shim.exists()
        assert "agentstore" not in json.loads(oc.read_text()).get("mcp", {})


# ---------------- zl (Zhanlu CLI) support ----------------


def _zl_cfg(home: Path):
    cfg = {
        "mcp": {
            "agentstore": {"type": "remote", "url": "http://127.0.0.1:9527/mcp/", "enabled": True},
            "other-mcp": {"type": "local"},
        },
        "share": "disabled",
        "permission": {"external_directory": {"/home/hehe/*": "allow"}, "edit": {"*": "allow"}},
        "plugin": [f"file://{home}/.agentstore/plugins/zhanlu", "file:///other/plugin"],
    }
    p = home / ".config" / "zhanlu" / "zhanlu.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2))
    return p


def test_reverse_merge_zl_preserves_user_config(fake_home):
    zl_path = _zl_cfg(fake_home)
    cfg = json.loads(zl_path.read_text())
    restored = uninstall._reverse_merge_zl(cfg)
    assert "agentstore" not in restored["mcp"]
    assert restored["mcp"]["other-mcp"] == {"type": "local"}
    assert restored["plugin"] == ["file:///other/plugin"]
    assert "share" not in restored
    assert restored["permission"] == cfg["permission"]  # untouched


def test_reverse_merge_zl_idempotent_and_cleans_empty(fake_home):
    cfg = {
        "mcp": {"agentstore": {"type": "remote"}},
        "share": "disabled",
        "plugin": [f"file://{fake_home}/.agentstore/plugins/zhanlu"],
    }
    once = uninstall._reverse_merge_zl(cfg)
    assert once == {}  # all keys were ours and are removed
    assert uninstall._reverse_merge_zl(once) == {}


def test_uninstall_write_reverses_zl_config(fake_home, monkeypatch):
    state, _shim = _setup_state(fake_home)
    (state / "plugins" / "zhanlu").mkdir(parents=True)
    zl_path = _zl_cfg(fake_home)
    monkeypatch.setattr(uninstall.daemon, "status", lambda port: {"running": False, "pid": None, "managed_by": "none"})
    from agentstore_cli.commands import service as svc_mod

    monkeypatch.setattr(svc_mod, "_systemd_available", lambda: False)

    uninstall.run(write=True, purge=False, opencode_config=None)

    restored = json.loads(zl_path.read_text())
    assert "agentstore" not in restored.get("mcp", {})
    assert f"file://{fake_home}/.agentstore/plugins/zhanlu" not in restored.get("plugin", [])
    assert restored["permission"] == {  # zl permission never touched
        "external_directory": {"/home/hehe/*": "allow"},
        "edit": {"*": "allow"},
    }


def test_uninstall_continues_when_kmem_restore_fails(fake_home, monkeypatch, capsys):
    """Review F6: kmem restore failure must not abort uninstall — zl config reversal and
    later steps still run, warning points at `agentstore kmem enable`"""
    state, _shim = _setup_state(fake_home)
    (state / "plugins" / "zhanlu").mkdir(parents=True)
    zl_path = _zl_cfg(fake_home)
    monkeypatch.setattr(uninstall.daemon, "status", lambda port: {"running": False, "pid": None, "managed_by": "none"})
    from agentstore_cli.commands import service as svc_mod

    monkeypatch.setattr(svc_mod, "_systemd_available", lambda: False)

    from agentstore_cli.commands import kmem

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(kmem, "restore_projects", _boom)

    uninstall.run(write=True, purge=False, opencode_config=None)

    restored = json.loads(zl_path.read_text())
    assert "agentstore" not in restored.get("mcp", {})  # reversal still happened
    assert "kmem restore failed" in capsys.readouterr().err
