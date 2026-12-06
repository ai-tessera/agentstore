"""sync serve three-tier strategy tests: probe → bootstrap (only stop own-launched/killed self-heal) → backoff"""

import json
import os
from unittest.mock import patch

import httpx
import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.storage.factory import get_file_storage
from agentstore.sync_service import SyncService, read_boot_record
from tests.test_sync import _auto_service  # reuse constructor

TARGET = {"url": "http://127.0.0.1:4096", "directory": "/tmp/x", "agent": "opencode"}


def _health_transport(request: httpx.Request) -> httpx.Response:
    """Only /global/health reachable (and only default 4096) transport"""
    if request.url.path == "/global/health" and request.url.port == 4096:
        return httpx.Response(200, json={"healthy": True, "version": "t"})
    return httpx.Response(404)


@pytest.mark.asyncio
async def test_probe_requires_healthy_identity(tmp_path):
    """Identity check: port has service but not opencode (no healthy field) → reject"""
    svc = _auto_service(tmp_path, "auto")

    def _foreign(request):
        return httpx.Response(200, json={"status": "ok"})  # non-opencode health response

    transport = httpx.MockTransport(_foreign)
    async with httpx.AsyncClient(transport=transport) as client:
        assert await svc._probe_opencode(client, "http://127.0.0.1:4096") is False

    transport2 = httpx.MockTransport(_health_transport)
    async with httpx.AsyncClient(transport=transport2) as client:
        assert await svc._probe_opencode(client, "http://127.0.0.1:4096") is True


def test_bootstrap_spawns_and_records(tmp_path, monkeypatch):
    """Bootstrap: spawn opencode serve + write pid record + return URL"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _auto_service(tmp_path, "auto")

    spawned = {}

    class _Proc:
        pid = 43210

    monkeypatch.setattr("shutil.which", lambda c: "/usr/bin/opencode")
    monkeypatch.setattr("subprocess.Popen", lambda args, **kw: spawned.update(args=args) or _Proc())
    monkeypatch.setattr(SyncService, "_port_free", staticmethod(lambda p: p == 4096))

    url = svc._bootstrap_serve(TARGET, 0)
    assert url == "http://127.0.0.1:4096"
    assert spawned["args"][:2] == ["/usr/bin/opencode", "serve"]
    rec = read_boot_record()
    assert rec["pid"] == 43210 and rec["by"] == "agentstore"


def test_bootstrap_falls_back_to_home_bins(tmp_path, monkeypatch):
    """systemd minimal PATH (shutil.which misses): probe ~/.opencode/bin etc. for the
    executable and spawn with its absolute path."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    binary = tmp_path / ".opencode" / "bin" / "opencode"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    svc = _auto_service(tmp_path, "auto")

    spawned = {}

    class _Proc:
        pid = 43211

    monkeypatch.setattr("shutil.which", lambda c: None)
    monkeypatch.setattr("subprocess.Popen", lambda args, **kw: spawned.update(args=args) or _Proc())
    monkeypatch.setattr(SyncService, "_port_free", staticmethod(lambda p: p == 4096))

    url = svc._bootstrap_serve(TARGET, 0)
    assert url == "http://127.0.0.1:4096"
    assert spawned["args"][0] == str(binary)


def test_bootstrap_absent_cli_returns_none(tmp_path, monkeypatch):
    """No which hit and no fallback executable -> None, no spawn attempt."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _auto_service(tmp_path, "auto")
    monkeypatch.setattr("shutil.which", lambda c: None)
    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not spawn")))
    assert svc._bootstrap_serve(TARGET, 0) is None


def test_resolve_agent_cli_non_executable_fallback(tmp_path, monkeypatch):
    """Fallback candidates must be executable files; a non-executable is ignored."""
    monkeypatch.setenv("HOME", str(tmp_path))
    binary = tmp_path / ".opencode" / "bin" / "opencode"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o644)
    monkeypatch.setattr("shutil.which", lambda c: None)
    from agentstore.sync_service import _resolve_agent_cli

    assert _resolve_agent_cli("opencode") is None


def test_bootstrap_reuses_alive_record(tmp_path, monkeypatch):
    """Bootstrap record alive and cmdline is opencode serve → reuse directly, no duplicate spawn"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    (tmp_path / ".agentstore" / "opencode-serve.json").write_text(
        json.dumps({"pid": os.getpid(), "port": 4096, "url": "http://127.0.0.1:4096", "by": "agentstore"})
    )
    svc = _auto_service(tmp_path, "auto")
    monkeypatch.setattr("shutil.which", lambda c: "/usr/bin/opencode")
    monkeypatch.setattr(
        "subprocess.Popen", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not re-spawn"))
    )

    class _R:
        stdout = "opencode serve --hostname 127.0.0.1 --port 4096"

    monkeypatch.setattr("subprocess.run", lambda *a, **kw: _R())
    assert svc._bootstrap_serve(TARGET, 0) == "http://127.0.0.1:4096"


def test_bootstrap_stale_pid_reused_by_other_process(tmp_path, monkeypatch):
    """Bootstrap record pid reused by unrelated process → treat as expired: clear record, re-spawn (F14)"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    (tmp_path / ".agentstore" / "opencode-serve.json").write_text(
        json.dumps({"pid": os.getpid(), "port": 4096, "url": "http://127.0.0.1:4096", "by": "agentstore"})
    )
    svc = _auto_service(tmp_path, "auto")
    monkeypatch.setattr("shutil.which", lambda c: "/usr/bin/opencode")

    class _R:
        stdout = "/usr/bin/python3 something-else"  # pid reused by other process

    monkeypatch.setattr("subprocess.run", lambda *a, **kw: _R())
    spawned = {}

    class _P:
        pid = 43210
        returncode = None

        def poll(self):
            return None

    def _popen(cmd, **kw):
        spawned["cmd"] = cmd
        return _P()

    monkeypatch.setattr("subprocess.Popen", _popen)
    # Configured port must be free at spawn time (mock: live machine may really hold 4096)
    monkeypatch.setattr(SyncService, "_port_free", staticmethod(lambda p: True))
    url = svc._bootstrap_serve(TARGET, 0)
    assert url is not None and spawned  # re-spawned
    assert json.loads((tmp_path / ".agentstore" / "opencode-serve.json").read_text())["pid"] == 43210


def test_kill_only_own_booted_serve(tmp_path, monkeypatch):
    """PID reuse protection: record alive but cmdline not opencode serve → don't kill, clear record"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    (tmp_path / ".agentstore" / "opencode-serve.json").write_text(
        json.dumps({"pid": os.getpid(), "port": 4096, "url": "http://127.0.0.1:4096", "by": "agentstore"})
    )
    svc = _auto_service(tmp_path, "auto")

    class _R:
        stdout = "/usr/bin/python3 something-else"  # pid reused by other process

    monkeypatch.setattr("subprocess.run", lambda *a, **kw: _R())
    svc._kill_booted_serve()  # no exception, no kill (os.getpid is self, mistaken kill = test process dies)
    assert read_boot_record() is None


@pytest.mark.asyncio
async def test_resolve_falls_through_to_bootstrap(tmp_path, monkeypatch):
    """Three-tier full chain: default/cascade ports unreachable → bootstrap takes over"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _auto_service(tmp_path, "auto")

    def _down(request):
        return httpx.Response(404)

    transport = httpx.MockTransport(_down)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))
    monkeypatch.setattr(SyncService, "_bootstrap_serve", lambda self, t, i: "http://127.0.0.1:4096")

    async def _ready(self, c, u, agent=None):
        return u == "http://127.0.0.1:4096"  # only bootstrap URL ready (default/cascade ports unreachable)

    monkeypatch.setattr(SyncService, "_probe_serve", _ready)

    async with httpx.AsyncClient(transport=transport) as client:
        url = await svc._resolve_opencode_url(client)
    assert url == "http://127.0.0.1:4096"


@pytest.mark.asyncio
async def test_resolve_returns_none_when_nothing_works(tmp_path, monkeypatch):
    """All unreachable and no opencode to bootstrap → None (outer backoff, no crash)"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _auto_service(tmp_path, "auto")

    def _down(request):
        return httpx.Response(404)

    transport = httpx.MockTransport(_down)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport))
    monkeypatch.setattr(SyncService, "_bootstrap_serve", lambda self, t, i: None)

    async with httpx.AsyncClient(transport=transport) as client:
        assert await svc._resolve_opencode_url(client) is None


# ---------------------------------------------------------------------------
# Agent-blind tier-② scan guard (2026-11-19 incident regression):
# opencode and zl serves both answer /global/health, so adopting another
# target's configured port backs up the WRONG agent's sessions under this
# target's label. tier-② must never adopt a port configured on another target.
# ---------------------------------------------------------------------------


def _two_target_service(tmp_path):
    """opencode:4096 (idx=0) + zl:4097 (idx=1), mirroring ~/.agentstore/config.yaml"""
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
storage: {{backend: local, path: {tmp_path}/data}}
sync:
  enabled: true
  targets:
    - url: http://127.0.0.1:4096
      directory: /proj/a
      agent: opencode
    - url: http://127.0.0.1:4097
      directory: /proj/b
      agent: zl
""")
    config = AgentStoreConfig(str(cfg_path))
    storage = get_file_storage(backend="local", storage_path=str(tmp_path / "store"))
    return SyncService(config, storage, "default")


async def _resolve_with_probe(svc, idx, alive_ports):
    """Resolve with port-aware probe (alive_ports: set of ports answering healthy), bootstrap disabled."""
    target = svc._targets[idx]

    async def _probe(self, client, url, agent=None):
        port = int(url.rsplit(":", 1)[1])
        return port in alive_ports

    with (
        patch.object(SyncService, "_probe_serve", _probe),
        patch.object(SyncService, "_bootstrap_serve", lambda self, t, i: None),
    ):
        async with httpx.AsyncClient() as client:
            return await svc._resolve_serve_url(client, target, idx)


@pytest.mark.asyncio
async def test_scan_never_adopts_other_target_port(tmp_path, monkeypatch):
    """4096 down + 4097 (zl's configured port) up → opencode target must NOT adopt 4097"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _two_target_service(tmp_path)
    url = await _resolve_with_probe(svc, 0, alive_ports={4097})
    assert url is None, f"target 0 adopted zl's serve: {url}"


@pytest.mark.asyncio
async def test_scan_never_adopts_other_target_port_symmetric(tmp_path, monkeypatch):
    """4097 down + 4096 (opencode's configured port) up → zl target must NOT adopt 4096"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _two_target_service(tmp_path)
    url = await _resolve_with_probe(svc, 1, alive_ports={4096})
    assert url is None, f"target 1 adopted opencode's serve: {url}"


@pytest.mark.asyncio
async def test_scan_still_adopts_unconfigured_port(tmp_path, monkeypatch):
    """Guard must not break the normal case: free port (4098, no target configured) still adopted"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _two_target_service(tmp_path)
    url = await _resolve_with_probe(svc, 0, alive_ports={4098})
    assert url == "http://127.0.0.1:4098"


@pytest.mark.asyncio
async def test_target_directories_uses_resolved_url(tmp_path, monkeypatch):
    """auto discovery must hit the resolved serve url, not the (possibly dead) configured one"""
    svc = _two_target_service(tmp_path)
    svc._targets[0]["directory"] = "auto"
    seen = {}

    async def _discover(self, client, base_url):
        seen["url"] = base_url
        return ["/proj/a"]

    monkeypatch.setattr(SyncService, "_discover_directories", _discover)
    async with httpx.AsyncClient() as client:
        dirs = await svc._target_directories(client, svc._targets[0], "http://127.0.0.1:4098")
    assert seen["url"] == "http://127.0.0.1:4098"
    assert dirs == ["/proj/a"]


# ------------------------------------------------------------------
# #9: configured-port bootstrap + /path identity probe + zombie reap
# ------------------------------------------------------------------


def _identity_transport(state_dirs: dict[int, str]):
    """/global/health healthy everywhere; /path returns per-port state dir."""

    def handle(request: httpx.Request) -> httpx.Response:
        port = request.url.port
        if request.url.path == "/global/health":
            return httpx.Response(200, json={"healthy": True, "version": "t"})
        if request.url.path == "/path":
            state = state_dirs.get(port)
            if state is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"state": state, "config": state.replace("state", "config")})
        return httpx.Response(404)

    return handle


@pytest.mark.asyncio
async def test_probe_identity_rejects_wrong_agent(tmp_path):
    """zl-on-opencode's-port answers healthy:true but /path says zhanlu -> reject for opencode"""
    svc = _auto_service(tmp_path, "auto")
    transport = httpx.MockTransport(_identity_transport({4096: "/home/u/.local/state/zhanlu"}))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await svc._probe_serve(client, "http://127.0.0.1:4096", "opencode") is False
        assert await svc._probe_serve(client, "http://127.0.0.1:4096", "zl") is True


@pytest.mark.asyncio
async def test_probe_identity_fallback_without_path(tmp_path):
    """Serve without /path endpoint -> healthy-only (backward compat)"""
    svc = _auto_service(tmp_path, "auto")

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/global/health":
            return httpx.Response(200, json={"healthy": True})
        return httpx.Response(404)

    transport = httpx.MockTransport(handle)
    async with httpx.AsyncClient(transport=transport) as client:
        assert await svc._probe_serve(client, "http://127.0.0.1:4096", "opencode") is True


@pytest.mark.asyncio
async def test_probe_identity_unknown_agent_healthy_only(tmp_path):
    """Agent without a known state-name mapping -> healthy-only probing"""
    svc = _auto_service(tmp_path, "auto")
    transport = httpx.MockTransport(_identity_transport({4096: "/anything/works"}))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await svc._probe_serve(client, "http://127.0.0.1:4096", "codex") is True


def test_bootstrap_binds_configured_port(tmp_path, monkeypatch):
    """Localhost target must bind its configured port (no dynamic scan)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _auto_service(tmp_path, "auto")
    spawned = {}

    class _Proc:
        pid = 44001

    monkeypatch.setattr("shutil.which", lambda c: "/usr/bin/opencode")
    monkeypatch.setattr("subprocess.Popen", lambda args, **kw: spawned.update(args=args) or _Proc())
    monkeypatch.setattr(SyncService, "_port_free", staticmethod(lambda p: True))

    url = svc._bootstrap_serve(TARGET, 0)
    assert url == "http://127.0.0.1:4096"
    assert "--port" in spawned["args"] and "4096" in spawned["args"]


def test_bootstrap_refuses_occupied_configured_port(tmp_path, monkeypatch):
    """Configured port occupied -> refuse to bind elsewhere (cross-wiring guard)"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _auto_service(tmp_path, "auto")
    monkeypatch.setattr("shutil.which", lambda c: "/usr/bin/opencode")
    monkeypatch.setattr(SyncService, "_port_free", staticmethod(lambda p: False))
    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not spawn")))
    assert svc._bootstrap_serve(TARGET, 0) is None


def test_bootstrap_scan_excludes_other_target_ports(tmp_path, monkeypatch):
    """Scan fallback (non-localhost url) must skip OTHER targets' configured ports"""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".agentstore").mkdir()
    svc = _auto_service(tmp_path, "auto")
    svc._targets = [
        {"url": "http://127.0.0.1:4096", "agent": "opencode", "directory": "auto"},
        {"url": "http://example.com", "agent": "zl", "directory": "auto"},
    ]
    spawned = {}

    class _Proc:
        pid = 44002

    monkeypatch.setattr("shutil.which", lambda c: "/usr/bin/zl")
    monkeypatch.setattr("subprocess.Popen", lambda args, **kw: spawned.update(args=args) or _Proc())
    monkeypatch.setattr(SyncService, "_port_free", staticmethod(lambda p: True))

    url = svc._bootstrap_serve(svc._targets[1], 1)
    assert url == "http://127.0.0.1:4097"  # first free port, 4096 excluded
    assert "4097" in spawned["args"] and "4096" not in spawned["args"]


def test_reap_boot_procs_collects_zombies(tmp_path):
    """Dead boot children are reaped (poll called) and dropped from the registry"""
    svc = _auto_service(tmp_path, "auto")
    calls = {"dead": 0, "alive": 0}

    class _Dead:
        def poll(self):
            calls["dead"] += 1
            return 1

    class _Alive:
        def poll(self):
            calls["alive"] += 1
            return None

    svc._boot_procs = {0: _Dead(), 1: _Alive()}
    svc._reap_boot_procs()
    assert calls == {"dead": 1, "alive": 1}
    assert list(svc._boot_procs) == [1]
