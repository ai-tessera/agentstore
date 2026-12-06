"""State consistency fix tests: status port fallback / stop orphan lookup with systemd guidance / MCP URL self-healing"""

import json

import pytest

from agentstore_cli import daemon
from agentstore_cli.commands import doctor


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def test_status_port_fallback_when_pidfile_missing(fake_home, monkeypatch):
    """pid file missing but port healthy (systemd managed scenario) -> running + managed_by=other"""
    monkeypatch.setattr(daemon, "read_pid", lambda: None)
    monkeypatch.setattr(daemon, "is_ready", lambda port, timeout=2.0: True)
    st = daemon.status(9527)
    assert st["running"] is True
    assert st["managed_by"] == "other"
    assert st["pid"] is None


def test_status_not_running_when_both_absent(fake_home, monkeypatch):
    monkeypatch.setattr(daemon, "read_pid", lambda: None)
    monkeypatch.setattr(daemon, "is_ready", lambda port, timeout=2.0: False)
    st = daemon.status(9527)
    assert st["running"] is False


def test_stop_orphan_via_port_lookup(fake_home, monkeypatch):
    """pid file invalid + non-systemd -> port lookup kills orphan process"""
    monkeypatch.setattr(daemon, "read_pid", lambda: None)
    monkeypatch.setattr(daemon, "is_ready", lambda port, timeout=2.0: True)
    monkeypatch.setattr(daemon, "_pid_by_port", lambda port: 43210)
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: type("R", (), {"stdout": "inactive"})())
    killed = []
    monkeypatch.setattr("os.kill", lambda pid, sig: killed.append((pid, sig)))
    pid = daemon.stop(port=9527)
    assert pid == 43210 and killed and killed[0][0] == 43210


def test_stop_defers_to_systemd(fake_home, monkeypatch, capsys):
    """systemd unit active: don't kill directly, guide to systemctl"""
    monkeypatch.setattr(daemon, "read_pid", lambda: None)
    monkeypatch.setattr("subprocess.run", lambda *a, **kw: type("R", (), {"stdout": "active"})())
    monkeypatch.setattr("os.kill", lambda *a: (_ for _ in ()).throw(AssertionError("should not kill")))
    assert daemon.stop(port=9527) is None
    assert "systemctl" in capsys.readouterr().out


def test_mcp_url_heal_on_drift(fake_home, monkeypatch):
    """opencode.json mcp url port drift -> self-heal rewrite + backup"""
    monkeypatch.chdir(fake_home)
    oc_dir = fake_home / ".config" / "opencode"
    oc_dir.mkdir(parents=True)
    oc = oc_dir / "opencode.json"
    oc.write_text(json.dumps({"mcp": {"agentstore": {"type": "remote", "url": "http://127.0.0.1:8080/mcp/"}}}))

    daemon._heal_mcp_url(9527)

    healed = json.loads(oc.read_text())
    assert healed["mcp"]["agentstore"]["url"] == "http://127.0.0.1:9527/mcp/"
    assert list(oc_dir.glob("opencode.json.bak-*"))
    daemon._heal_mcp_url(9527)  # idempotent: second run no longer rewrites
    assert len(list(oc_dir.glob("opencode.json.bak-*"))) == 1


def test_doctor_mcp_url_check(fake_home, monkeypatch):
    """doctor consistency check: drift shows red, match shows green, no config skipped"""
    oc_dir = fake_home / ".config" / "opencode"
    oc_dir.mkdir(parents=True)
    oc = oc_dir / "opencode.json"
    monkeypatch.setattr(daemon, "default_port", lambda: 9527)

    oc.write_text(json.dumps({"mcp": {"agentstore": {"url": "http://127.0.0.1:8080/mcp/"}}}))
    r = doctor._mcp_url_check()
    assert r["ok"] is False and "8080" in r["detail"] and "9527" in r["detail"]

    oc.write_text(json.dumps({"mcp": {"agentstore": {"url": "http://127.0.0.1:9527/mcp/"}}}))
    assert doctor._mcp_url_check()["ok"] is True

    oc.unlink()
    assert doctor._mcp_url_check()["ok"] is True
