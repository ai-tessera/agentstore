"""Setup cli command tests"""

import json

import pytest
import typer

from agentstore_cli import main
from agentstore_cli.commands import service as svc


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("agentstore_cli.commands.setup._resolve_port", lambda port: 9527)
    return tmp_path


def test_setup_smoke(fake_home, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _c: "/usr/bin/opencode")
    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("")
    main.setup.run(
        write=False, check=False, opencode_config=None, agent="opencode", zl_config=None, port=None, prefetch=False
    )


def test_setup_write_auto_installs_systemd(fake_home, monkeypatch):
    """setup --write chains into service install when systemd is available (default management shape)"""
    monkeypatch.setattr("shutil.which", lambda _c: "/usr/bin/opencode")
    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("")

    called = []
    monkeypatch.setattr(svc, "_systemd_available", lambda: True)
    monkeypatch.setattr(
        svc, "install", lambda system, port, force: called.append({"system": system, "port": port, "force": force})
    )

    main.setup.run(
        write=True, check=False, opencode_config=None, agent="opencode", zl_config=None, port=None, prefetch=False
    )
    assert called == [{"system": False, "port": 9527, "force": False}]


def test_setup_write_skips_systemd_when_unavailable(fake_home, monkeypatch):
    """setup --write degrades gracefully without systemd (container/macOS) — no failure"""
    monkeypatch.setattr("shutil.which", lambda _c: "/usr/bin/opencode")
    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("")

    called = []
    monkeypatch.setattr(svc, "_systemd_available", lambda: False)
    monkeypatch.setattr(
        svc, "install", lambda system, port, force: called.append({"system": system, "port": port, "force": force})
    )

    main.setup.run(
        write=True, check=False, opencode_config=None, agent="opencode", zl_config=None, port=None, prefetch=False
    )
    assert called == []


def test_setup_write_tolerates_service_install_failure(fake_home, monkeypatch):
    """setup --write succeeds even if service install aborts (e.g. unmarked unit without --force)"""
    monkeypatch.setattr("shutil.which", lambda _c: "/usr/bin/opencode")
    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("")

    monkeypatch.setattr(svc, "_systemd_available", lambda: True)

    def _fail(system, port, force):
        raise typer.Exit(1)

    monkeypatch.setattr(svc, "install", _fail)
    main.setup.run(
        write=True, check=False, opencode_config=None, agent="opencode", zl_config=None, port=None, prefetch=False
    )  # must not raise


def test_setup_codex_write_auto_installs_service(fake_home, monkeypatch):
    """setup --agent codex --write chains into service install (parity with the opencode path)"""
    monkeypatch.setattr("agentstore_cli.commands.codex_setup.setup_codex", lambda write, **kwargs: None)
    called = []
    monkeypatch.setattr(svc, "_systemd_available", lambda: True)
    monkeypatch.setattr(
        svc, "install", lambda system, port, force: called.append({"system": system, "port": port, "force": force})
    )

    main.setup.run(
        write=True, check=False, opencode_config=None, agent="codex", zl_config=None, port=None, prefetch=False
    )
    assert called == [{"system": False, "port": 9527, "force": False}]


def test_setup_codex_preview_skips_service_install(fake_home, monkeypatch):
    """codex preview (no --write) modifies nothing, including the service"""
    monkeypatch.setattr("agentstore_cli.commands.codex_setup.setup_codex", lambda write, **kwargs: None)
    called = []
    monkeypatch.setattr(svc, "_systemd_available", lambda: True)
    monkeypatch.setattr(svc, "install", lambda system, port, force: called.append(1))

    main.setup.run(
        write=False, check=False, opencode_config=None, agent="codex", zl_config=None, port=None, prefetch=False
    )
    assert called == []


def test_storage_backend_defaults_and_local(fake_home):
    """_storage_backend: missing config → s3; explicit local honored; corrupt yaml → s3 (safe default)"""
    from agentstore_cli.commands import setup as setup_mod

    assert setup_mod._storage_backend() == "s3"  # no config.yaml yet

    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("storage:\n  backend: local\n  path: /tmp/x\n")
    assert setup_mod._storage_backend() == "local"

    (config_dir / "config.yaml").write_text(": : not yaml [")
    assert setup_mod._storage_backend() == "s3"


def test_credentials_filled_local_backend(fake_home):
    """Local storage backend needs no bucket credentials (trial mode): gate reports N/A, systemd gate unblocks"""
    from agentstore_cli.commands import setup as setup_mod

    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("storage:\n  backend: local\n")

    filled, status = setup_mod._credentials_filled()
    assert filled is True
    assert "local" in status


def test_credentials_filled_s3_backend_missing_ak(fake_home, monkeypatch):
    """S3 backend without AK/SK keeps blocking (existing behavior preserved)"""
    from agentstore_cli.commands import setup as setup_mod

    monkeypatch.setattr("agentstore_cli.daemon.load_exports", lambda _p: {})
    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("storage:\n  backend: s3\n")

    filled, status = setup_mod._credentials_filled()
    assert filled is False
    assert "AK/SK" in status


def test_setup_check_local_backend_skips_credential_problem(fake_home, capsys):
    """setup --check: local backend drops the credentials problem (plugin/opencode problems still reported)"""
    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("storage:\n  backend: local\n")

    with pytest.raises(typer.Exit):  # plugin/opencode problems remain in this bare fake_home
        main.setup.run(
            write=False, check=True, opencode_config=None, agent="opencode", zl_config=None, port=None, prefetch=False
        )
    captured = capsys.readouterr()
    assert "Credentials not filled" not in (captured.out + captured.err)


# ---------------- zl (Zhanlu CLI) support ----------------


def test_setup_gather_plan_uses_selected_port(fake_home):
    """MCP URL follows --port instead of the hardcoded 8080 default."""
    from agentstore_cli.commands import setup as setup_mod

    oc = fake_home / ".config" / "opencode" / "opencode.json"
    oc.parent.mkdir(parents=True)
    oc.write_text("{}")
    plan = setup_mod._gather_plan(fake_home, oc, port=9999)
    assert plan["port"] == 9999
    assert plan["opencode"]["merged"]["mcp"]["agentstore"]["url"] == "http://127.0.0.1:9999/mcp/"


def test_setup_write_skips_service_when_fastembed_missing(fake_home, monkeypatch):
    """Missing fastembed weights must stop before service start, not create a crash-loop."""
    from agentstore_cli.commands import setup as setup_mod

    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text(
        "embedder:\n  provider: fastembed\n  config:\n    model: intfloat/multilingual-e5-large\n"
    )
    monkeypatch.setattr(
        setup_mod.embedder_cmd,
        "status_for_config",
        lambda cfg: {"required": True, "complete": False, "cache_dir": "/tmp/none", "provider": "fastembed"},
    )
    called = []
    monkeypatch.setattr(svc, "_service_manager_available", lambda: True)
    monkeypatch.setattr(svc, "install", lambda system, port, force: called.append(port))

    setup_mod.run(
        write=True,
        check=False,
        opencode_config=None,
        agent="opencode",
        zl_config=None,
        port=None,
        prefetch=False,
    )
    assert called == []


def test_setup_write_custom_embedder_starts_without_fastembed(fake_home, monkeypatch):
    """Custom embedder services do not depend on fastembed; setup must keep starting the service."""
    from agentstore_cli.commands import setup as setup_mod

    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text(
        "embedder:\n"
        "  provider: openai\n"
        "  config:\n"
        "    model: text-embedding-3-small\n"
        "    openai_base_url: https://example.invalid/v1\n"
        "    api_key: test\n"
    )
    called = []
    monkeypatch.setattr(svc, "_service_manager_available", lambda: True)
    monkeypatch.setattr(svc, "install", lambda system, port, force: called.append(port))

    setup_mod.run(
        write=True,
        check=False,
        opencode_config=None,
        agent="opencode",
        zl_config=None,
        port=None,
        prefetch=False,
    )
    assert called == [9527]


def test_setup_write_prefetch_downloads_before_service(fake_home, monkeypatch):
    from agentstore_cli.commands import setup as setup_mod

    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text(
        "embedder:\n  provider: fastembed\n  config:\n    model: intfloat/multilingual-e5-large\n"
    )
    monkeypatch.setattr(
        setup_mod.embedder_cmd,
        "status_for_config",
        lambda cfg: {"required": True, "complete": False, "cache_dir": "/tmp/none", "provider": "fastembed"},
    )
    downloads = []
    monkeypatch.setattr(
        setup_mod.embedder_cmd,
        "prefetch_for_config",
        lambda cfg: downloads.append(cfg) or {"required": True, "complete": True},
    )
    called = []
    monkeypatch.setattr(svc, "_service_manager_available", lambda: True)
    monkeypatch.setattr(svc, "install", lambda system, port, force: called.append(port))

    setup_mod.run(
        write=True,
        check=False,
        opencode_config=None,
        agent="opencode",
        zl_config=None,
        port=None,
        prefetch=True,
    )
    assert downloads == [config_dir / "config.yaml"]
    assert called == [9527]


def test_setup_zl_merge_preserves_permission(fake_home):
    """_merge_zl adds plugin/mcp/share but never touches zl's curated permission object"""
    from agentstore_cli.commands import setup as setup_mod

    existing = {
        "permission": {"external_directory": {"/work/*": "allow"}, "edit": {"*": "allow"}},
        "model": "kimi-k3",
    }
    merged = setup_mod._merge_zl(existing)
    assert merged["permission"] == existing["permission"]  # untouched
    assert merged["model"] == "kimi-k3"
    assert merged["mcp"]["agentstore"]["type"] == "remote"
    assert merged["share"] == "disabled"
    assert merged["plugin"] == [f"file://{fake_home}/.agentstore/plugins/zhanlu"]
    assert "$schema" not in merged  # zhanlu.json carries no schema field

    # idempotent: re-merge does not duplicate the plugin entry
    remerged = setup_mod._merge_zl(merged)
    assert remerged["plugin"].count(f"file://{fake_home}/.agentstore/plugins/zhanlu") == 1


def test_setup_zl_write_creates_plugin_copy_and_config(fake_home, monkeypatch):
    """setup --write --agent zl: copies the opencode plugin as zl's dedicated copy, then creates zhanlu.json"""
    monkeypatch.setattr(svc, "_systemd_available", lambda: False)
    state = fake_home / ".agentstore"
    state.mkdir(parents=True)
    (state / "config.yaml").write_text("storage:\n  backend: local\n")
    src_plugin = state / "plugins" / "opencode"
    src_plugin.mkdir(parents=True)
    (src_plugin / "package.json").write_text('{"name":"@agentstore/opencode-plugin"}')
    (src_plugin / "opencode-mem0.ts").write_text("// plugin\n")
    # zl installed (binary present) but zhanlu.json not yet created
    zl_bin = fake_home / ".zhanlu" / "bin"
    zl_bin.mkdir(parents=True)
    (zl_bin / "zl").write_text("#!/bin/sh\n")

    main.setup.run(write=True, check=False, opencode_config=None, agent="zl", zl_config=None, port=None, prefetch=False)

    zl_plugin = state / "plugins" / "zhanlu"
    assert (zl_plugin / "package.json").exists()  # independent copy made
    assert (zl_plugin / "opencode-mem0.ts").exists()
    cfg = json.loads((fake_home / ".config" / "zhanlu" / "zhanlu.json").read_text())
    assert cfg["plugin"] == [f"file://{zl_plugin}"]
    assert cfg["mcp"]["agentstore"]["enabled"] is True
    assert cfg["share"] == "disabled"


def test_setup_check_zl_requires_zl_binary(fake_home):
    """setup --check --agent zl without zl installed fails validation"""
    config_dir = fake_home / ".agentstore"
    config_dir.mkdir(parents=True)
    (config_dir / "config.yaml").write_text("storage:\n  backend: local\n")

    with pytest.raises(typer.Exit):
        main.setup.run(
            write=False, check=True, opencode_config=None, agent="zl", zl_config=None, port=None, prefetch=False
        )


def test_setup_unknown_agent_rejected(fake_home):
    with pytest.raises(typer.Exit):
        main.setup.run(
            write=False, check=False, opencode_config=None, agent="cursor", zl_config=None, port=None, prefetch=False
        )


def test_setup_zl_writes_agent_marker(fake_home, monkeypatch):
    """setup --agent zl --write: zl plugin copy carries .agentstore-agent=zl; opencode dir backfilled with opencode"""
    monkeypatch.setattr(svc, "_systemd_available", lambda: False)
    state = fake_home / ".agentstore"
    state.mkdir(parents=True)
    (state / "config.yaml").write_text("storage:\n  backend: local\n")
    src_plugin = state / "plugins" / "opencode"
    src_plugin.mkdir(parents=True)
    (src_plugin / "package.json").write_text('{"name":"@agentstore/opencode-plugin"}')
    zl_bin = fake_home / ".zhanlu" / "bin"
    zl_bin.mkdir(parents=True)
    (zl_bin / "zl").write_text("#!/bin/sh\n")

    # agent="all": zl branch provisions the zl copy + zl marker; opencode branch backfills its marker
    # (opencode.json absent → merge warns/skips but marker backfill must still run)
    main.setup.run(
        write=True, check=False, opencode_config=None, agent="all", zl_config=None, port=None, prefetch=False
    )

    assert (state / "plugins" / "zhanlu" / ".agentstore-agent").read_text().strip() == "zl"
    assert (src_plugin / ".agentstore-agent").read_text().strip() == "opencode"


def test_ensure_agent_marker_corrects_stale_value(fake_home):
    """Marker with wrong agent value (dir copied between agents) gets corrected"""
    from agentstore_cli.commands import setup as setup_mod

    plugin = fake_home / ".agentstore" / "plugins" / "zhanlu"
    plugin.mkdir(parents=True)
    (plugin / "package.json").write_text("{}")
    (plugin / ".agentstore-agent").write_text("opencode\n")  # stale from copytree
    assert setup_mod._ensure_agent_marker(plugin, "zl") is True
    assert (plugin / ".agentstore-agent").read_text().strip() == "zl"
    assert setup_mod._ensure_agent_marker(plugin, "zl") is False  # idempotent
    # Missing plugin dir → no-op
    assert setup_mod._ensure_agent_marker(fake_home / ".agentstore" / "plugins" / "nope", "zl") is False


def test_setup_zl_continues_when_kmem_disable_fails(fake_home, monkeypatch, capsys):
    """Review F6: kmem disable failure must not abort setup — config merge and marker still land,
    a loud warning tells the user to re-run `agentstore kmem disable`"""
    monkeypatch.setattr(svc, "_systemd_available", lambda: False)
    state = fake_home / ".agentstore"
    state.mkdir(parents=True)
    (state / "config.yaml").write_text("storage:\n  backend: local\n")
    src_plugin = state / "plugins" / "opencode"
    src_plugin.mkdir(parents=True)
    (src_plugin / "package.json").write_text('{"name":"@agentstore/opencode-plugin"}')
    zl_bin = fake_home / ".zhanlu" / "bin"
    zl_bin.mkdir(parents=True)
    (zl_bin / "zl").write_text("#!/bin/sh\n")

    from agentstore_cli.commands import kmem

    def _boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(kmem, "disable_projects", _boom)

    main.setup.run(write=True, check=False, opencode_config=None, agent="zl", zl_config=None, port=None, prefetch=False)

    zl_json = fake_home / ".config" / "zhanlu" / "zhanlu.json"
    assert json.loads(zl_json.read_text())["share"] == "disabled"  # config merge still landed
    assert (state / "plugins" / "zhanlu" / ".agentstore-agent").read_text().strip() == "zl"
    assert "kmem disable failed" in capsys.readouterr().err
