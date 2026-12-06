"""T2 tests: agentstore plugin list/install/uninstall commands."""

import json

import pytest
import typer

from agentstore_cli import agent_integration as _ai
from agentstore_cli import plugin_manifest as pm
from agentstore_cli.commands import plugin as plugin_cmd


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def _mk_plugin_src(tmp_path, name="@agentstore/opencode-plugin", version="0.1.0", with_node_modules=True):
    src = tmp_path / "src-plugin"
    src.mkdir()
    (src / "package.json").write_text(json.dumps({"name": name, "version": version}))
    (src / "opencode-mem0.ts").write_text("// entry")
    if with_node_modules:
        (src / "node_modules").mkdir()
    return src


def _mk_installed(fake_home, dirname="opencode", with_manifest=True, marker="opencode"):
    d = fake_home / ".agentstore" / "plugins" / dirname
    d.mkdir(parents=True)
    (d / "package.json").write_text(json.dumps({"name": "@agentstore/opencode-plugin", "version": "0.1.0"}))
    if marker:
        (d / ".agentstore-agent").write_text(marker + "\n")
    if with_manifest:
        pm.write_manifest(
            d,
            pm.make_manifest(
                name="@agentstore/opencode-plugin",
                version="0.1.0",
                source="bundled:0.0.1",
                agentstore_min_version="0.0.1",
                host_agent="opencode",
            ),
        )
    return d


class TestServiceCompat:
    def test_ok(self):
        m = {"agentstore_min_version": "0.0.1"}
        assert "ok" in plugin_cmd._service_compat(m, "0.0.1")

    def test_below_min_hard_blocks(self):
        m = {"agentstore_min_version": "0.0.2"}
        assert "BLOCKED" in plugin_cmd._service_compat(m, "0.0.1")

    def test_unreachable_service(self):
        assert "unreachable" in plugin_cmd._service_compat({"agentstore_min_version": "0.0.1"}, None)

    def test_no_manifest_unknown(self):
        assert "unknown" in plugin_cmd._service_compat(None, "0.0.1")


class TestHostCompat:
    def test_opencode_in_range(self, fake_home, monkeypatch):
        spec = _ai.load_spec("opencode")
        monkeypatch.setattr(_ai, "probe_host_version", lambda _s: "1.19.4")
        m = {"host": {"agent": "opencode", "constraint": ">=1.19.0 <2.0.0"}}
        assert "ok" in plugin_cmd._host_compat(m, spec)

    def test_opencode_2x_mismatch(self, fake_home, monkeypatch):
        spec = _ai.load_spec("opencode")
        monkeypatch.setattr(_ai, "probe_host_version", lambda _s: "2.0.1")
        m = {"host": {"agent": "opencode", "constraint": ">=1.19.0 <2.0.0"}}
        assert "MISMATCH" in plugin_cmd._host_compat(m, spec)

    def test_zl_brand_version_enforced(self, fake_home, monkeypatch):
        # zl pins its own brand version (>=1.7.1); the underlying opencode version
        # is deliberately out of scope (no machine-readable channel exposes it)
        spec = _ai.load_spec("zl")
        monkeypatch.setattr(_ai, "probe_host_version", lambda _s: "1.7.1")
        m = {"host": {"agent": "zl", "constraint": ">=1.7.1"}}
        assert "ok" in plugin_cmd._host_compat(m, spec)
        monkeypatch.setattr(_ai, "probe_host_version", lambda _s: "1.6.0")
        assert "MISMATCH" in plugin_cmd._host_compat(m, spec)

    def test_host_not_detected(self, fake_home, monkeypatch):
        spec = _ai.load_spec("opencode")
        monkeypatch.setattr(_ai, "probe_host_version", lambda _s: None)
        m = {"host": {"agent": "opencode", "constraint": ">=1.19.0 <2.0.0"}}
        assert "not detected" in plugin_cmd._host_compat(m, spec)


class TestList:
    def test_empty(self, fake_home, capsys):
        plugin_cmd.list_cmd()
        assert "No plugins" in capsys.readouterr().out

    def test_legacy_and_manifest_rows(self, fake_home, monkeypatch, capsys):
        _mk_installed(fake_home, "opencode", with_manifest=True)
        _mk_installed(fake_home, "legacy-x", with_manifest=False, marker=None)
        monkeypatch.setattr(plugin_cmd, "_service_version", lambda: "0.0.1")
        monkeypatch.setattr(_ai, "probe_host_version", lambda _s: "1.19.4")
        plugin_cmd.list_cmd()
        out = capsys.readouterr().out
        # rich folds long tokens mid-word in narrow consoles — assert wrap-proof substrings
        assert "agentstore" in out and "0.1.0" in out
        assert "legacy (no" in out
        assert "bundled:0." in out
        assert "ok (service" in out

    def test_service_unreachable_degrades(self, fake_home, monkeypatch, capsys):
        _mk_installed(fake_home)
        monkeypatch.setattr(plugin_cmd, "_service_version", lambda: None)
        monkeypatch.setattr(_ai, "probe_host_version", lambda _s: None)
        plugin_cmd.list_cmd()
        out = capsys.readouterr().out
        assert "unreachable" in out


class TestInstall:
    def test_install_copies_and_stamps(self, fake_home, tmp_path):
        src = _mk_plugin_src(tmp_path)
        plugin_cmd.install_cmd(agent="opencode", from_dir=src, force=False)
        dest = fake_home / ".agentstore" / "plugins" / "opencode"
        assert (dest / "opencode-mem0.ts").exists()
        assert (dest / ".agentstore-agent").read_text().strip() == "opencode"
        m = pm.read_manifest(dest)
        assert m["name"] == "@agentstore/opencode-plugin"
        assert m["source"].startswith("bundled:")
        assert m["host"] == {"agent": "opencode", "constraint": pm.HOST_CONSTRAINT}

    def test_install_zl_stamps_brand_constraint(self, fake_home, tmp_path):
        src = _mk_plugin_src(tmp_path)
        plugin_cmd.install_cmd(agent="zl", from_dir=src, force=False)
        m = pm.read_manifest(fake_home / ".agentstore" / "plugins" / "zhanlu")
        assert m["host"] == {"agent": "zl", "constraint": ">=1.7.1"}

    def test_existing_dir_requires_force(self, fake_home, tmp_path):
        _mk_installed(fake_home)
        src = _mk_plugin_src(tmp_path)
        with pytest.raises(typer.Exit):
            plugin_cmd.install_cmd(agent="opencode", from_dir=src, force=False)
        plugin_cmd.install_cmd(agent="opencode", from_dir=src, force=True)
        assert (fake_home / ".agentstore" / "plugins" / "opencode" / "opencode-mem0.ts").exists()

    def test_rejects_bad_source_and_unknown_agent(self, fake_home, tmp_path):
        bad = tmp_path / "bad"
        bad.mkdir()
        with pytest.raises(typer.Exit):
            plugin_cmd.install_cmd(agent="opencode", from_dir=bad, force=False)
        with pytest.raises(typer.Exit):
            plugin_cmd.install_cmd(agent="claude-code", from_dir=_mk_plugin_src(tmp_path), force=False)

    def test_missing_node_modules_warns(self, fake_home, tmp_path, capsys):
        src = _mk_plugin_src(tmp_path, with_node_modules=False)
        plugin_cmd.install_cmd(agent="opencode", from_dir=src, force=False)
        assert "node_modules" in capsys.readouterr().out


class TestUninstall:
    def test_preview_writes_nothing(self, fake_home, capsys):
        d = _mk_installed(fake_home)
        plugin_cmd.uninstall_cmd(agent="opencode", write=False, keep_dir=False, config=None)
        assert "preview" in capsys.readouterr().out
        assert d.exists()

    def test_write_reverse_merges_and_deletes(self, fake_home):
        d = _mk_installed(fake_home)
        cfg = fake_home / ".config" / "opencode" / "opencode.json"
        cfg.parent.mkdir(parents=True)
        spec = _ai.load_spec("opencode")
        cfg.write_text(json.dumps(_ai.merge_config(spec, {"model": "m"}, cwd=fake_home)))
        plugin_cmd.uninstall_cmd(agent="opencode", write=True, keep_dir=False, config=None)
        assert not d.exists()
        restored = json.loads(cfg.read_text())
        assert "mcp" not in restored and "plugin" not in restored
        assert restored["model"] == "m"
        assert list(cfg.parent.glob("opencode.json.bak-*"))  # backup taken

    def test_write_zl_runs_governance(self, fake_home, monkeypatch):
        d = _mk_installed(fake_home, "zhanlu", marker="zl")
        calls = []
        import agentstore_cli.commands.kmem as kmem

        monkeypatch.setattr(kmem, "restore_projects", lambda: calls.append("restore") or ["p1"])
        plugin_cmd.uninstall_cmd(agent="zl", write=True, keep_dir=False, config=None)
        assert calls == ["restore"]
        assert not d.exists()

    def test_keep_dir(self, fake_home):
        d = _mk_installed(fake_home)
        plugin_cmd.uninstall_cmd(agent="opencode", write=True, keep_dir=True, config=None)
        assert d.exists()

    def test_unknown_agent_rejected(self, fake_home):
        with pytest.raises(typer.Exit):
            plugin_cmd.uninstall_cmd(agent="claude-code", write=True, keep_dir=False, config=None)
