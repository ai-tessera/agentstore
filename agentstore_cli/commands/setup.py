"""agentstore setup configuration wizard

Default preview (modifies no files), --write actually executes (auto-backup old config before modify), --check
validates only.
"""

import json
import shutil
from datetime import datetime
from pathlib import Path

import typer
from rich.console import Console

from agentstore_cli import agent_integration as _ai
from agentstore_cli import daemon
from agentstore_cli.client import make_table
from agentstore_cli.commands import embedder as embedder_cmd
from agentstore_cli.commands import service as svc

console = Console()
err = Console(stderr=True)

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"


def _state_dir() -> Path:
    """~/.agentstore (evaluated at call time, supports test HOME replacement)"""
    return Path.home() / ".agentstore"


def _opencode_spec() -> dict:
    return _ai.load_spec("opencode")


def _plugin_dir() -> Path:
    return _ai.plugin_dir(_opencode_spec())


def _zl_spec() -> dict:
    return _ai.load_spec("zl")


def _zl_plugin_dir() -> Path:
    """zl (Zhanlu CLI) gets its own plugin copy so opencode/zl plugin versions can diverge independently"""
    return _ai.plugin_dir(_zl_spec())


def _mcp_url(port: int | None = None) -> str:
    """MCP service address for the selected port (defaults to the last used port)."""
    return f"http://127.0.0.1:{port or daemon.default_port()}/mcp/"


def _set_mcp_port(merged: dict, port: int) -> dict:
    mcp = merged.setdefault("mcp", {}).setdefault("agentstore", {})
    mcp["url"] = _mcp_url(port)
    return merged


def _template(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


def _find_opencode_config(cwd: Path, explicit: str | None) -> Path | None:
    """Detect opencode.json: --opencode-config > ./opencode.json > ~/.config/opencode/opencode.json
    (descriptor-driven since pland #36 T4)"""
    return _ai.find_config(_opencode_spec(), explicit, cwd)


def _find_zl_config(explicit: str | None) -> Path | None:
    """Detect zl (Zhanlu CLI) config: explicit path > ~/.config/zhanlu/zhanlu.json (global only, per design).

    Returns the global path even when missing if the zl binary is installed (setup will create the config).
    Descriptor-driven since pland #36 T5 (agent_specs/zl.json).
    """
    return _ai.find_config(_zl_spec(), explicit)


def _merge_opencode(existing: dict) -> dict:
    """Merge agentstore config block (preserve user's existing config; mcp/permission deep merged).
    Descriptor-driven since pland #36 T4 (agent_specs/opencode.json)."""
    return _ai.merge_config(_opencode_spec(), existing)


def _merge_zl(existing: dict) -> dict:
    """Merge agentstore block into zhanlu.json (zl is an OpenCode v1.19.x derivative with identical
    plugin/mcp/share semantics). Differences vs _merge_opencode:
    - plugin entry points at the zl-dedicated copy (~/.agentstore/plugins/zhanlu)
    - permission is NOT touched: zl users curate external_directory as per-path objects, and the
      "/home/hehe/*"-style rules already cover the plugin dir
    - no $schema is added (zhanlu.json has no schema field in the wild)
    Descriptor-driven since pland #36 T5 (agent_specs/zl.json).
    """
    return _ai.merge_config(_zl_spec(), existing)


def _backup(path: Path) -> Path | None:
    """Auto-backup before modify: <file>.bak-YYYYMMDD-HHMMSS"""
    if not path.exists():
        return None
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{ts}")
    shutil.copy2(path, backup)
    return backup


def _ensure_agent_marker(plugin_dir: Path, agent: str) -> bool:
    """Write .agentstore-agent marker into the plugin dir (pland #37 agent dimension).

    The plugin reads this marker to stamp memory metadata.source with the real host agent
    (opencode | zl | ...). Idempotent: an existing marker with the same value is kept;
    a stale marker with a DIFFERENT value is corrected (e.g. dir copied between agents).
    Returns True when the file was written.
    """
    if not (plugin_dir / "package.json").exists():
        return False
    marker = plugin_dir / ".agentstore-agent"
    try:
        if marker.exists() and marker.read_text(encoding="utf-8").strip() == agent:
            return False
    except OSError:
        pass
    marker.write_text(agent + "\n", encoding="utf-8")
    return True


def _storage_backend() -> str:
    """Read storage.backend from ~/.agentstore/config.yaml (default "s3"; robust to missing/corrupt file).

    Same semantics as doctor's backend detection — keep both in sync.
    """
    cfg_path = _state_dir() / "config.yaml"
    try:
        if cfg_path.exists():
            import yaml

            return (yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}).get("storage", {}).get(
                "backend", "s3"
            ) or "s3"
    except Exception:
        pass
    return "s3"


def _credentials_filled() -> tuple[bool, str]:
    """Credential readiness check (plan A merged chain: shell env / exports file / config.yaml literals)

    Returns (is_ready, status_description). Local storage backend needs no bucket credentials (trial mode).
    """
    if _storage_backend() == "local":
        return True, "N/A (local backend, trial mode)"
    from agentstore_cli import daemon

    env = daemon.load_exports(None)
    ak = env.get("VECTOR_ACCESS_KEY", "")
    sk = env.get("VECTOR_SECRET_KEY", "")
    if ak and sk and "fill_here" not in ak and "fill_here" not in sk:
        return True, "OK, filled"
    return False, "AK/SK not filled"


def _gather_plan(
    cwd: Path,
    opencode_cfg: Path | None,
    zl_cfg: Path | None = None,
    include_zl: bool = False,
    port: int | None = None,
) -> dict:
    """Gather setup actions and validation status"""
    config_yaml = _state_dir() / "config.yaml"
    exports = _state_dir() / "exports"
    filled, cred_status = _credentials_filled()
    plan = {
        "config_yaml": {"path": config_yaml, "exists": config_yaml.exists()},
        "credentials": {"filled": filled, "status": cred_status},
        "exports_exists": exports.exists(),
        "port": port or daemon.default_port(),
        "opencode": {"path": opencode_cfg, "exists": bool(opencode_cfg and opencode_cfg.exists())},
        "plugin": {"path": _plugin_dir(), "exists": (_plugin_dir() / "package.json").exists()},
    }
    if opencode_cfg and opencode_cfg.exists():
        try:
            existing = json.loads(opencode_cfg.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            existing = {}
        merged = _merge_opencode(existing)
        plan["opencode"]["merged"] = _set_mcp_port(merged, plan["port"])
        plan["opencode"]["existing"] = existing
    if include_zl:
        plan["zl"] = {"path": zl_cfg, "exists": bool(zl_cfg and zl_cfg.exists())}
        plan["zl_plugin"] = {
            "path": _zl_plugin_dir(),
            "exists": (_zl_plugin_dir() / "package.json").exists(),
        }
        if zl_cfg and zl_cfg.exists():
            try:
                zl_existing = json.loads(zl_cfg.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                zl_existing = {}
            merged = _merge_zl(zl_existing)
            plan["zl"]["merged"] = _set_mcp_port(merged, plan["port"])
            plan["zl"]["existing"] = zl_existing
    return plan


def _print_plan(plan: dict):
    table = make_table(title="agentstore setup execution plan (preview, no files modified)")
    table.add_column("Item", overflow="fold")
    table.add_column("Status", width=14)
    table.add_column("Detail", overflow="fold")

    cy = plan["config_yaml"]
    table.add_row(
        f"Config {cy['path']}",
        "Exists (keep)" if cy["exists"] else "Will create",
        "Copy from template" if not cy["exists"] else "Don't overwrite",
    )
    cred = plan["credentials"]
    cred_note = "Credentials maintained in config.yaml" + (
        "; ~/.agentstore/exports exists (takes priority)" if plan["exports_exists"] else ""
    )
    table.add_row("Credentials (config.yaml/exports/env)", cred["status"], cred_note)
    table.add_row("Service port", str(plan["port"]), f"MCP: {_mcp_url(plan['port'])}")

    oc = plan["opencode"]
    if oc["path"]:
        table.add_row(
            f"OpenCode config {oc['path']}",
            "Will merge (backup first)" if oc["exists"] else "Will create",
            "Append agentstore block (plugin/mcp/share/permission), keep existing config",
        )
    else:
        table.add_row("OpenCode config", "Not found", "Use --opencode-config to specify, or run in project directory")
    table.add_row(
        f"Plugin {plan['plugin']['path']}",
        "✅ Present" if plan["plugin"]["exists"] else "❌ Missing",
        "" if plan["plugin"]["exists"] else "Run install.sh first (or copy plugins/opencode from release package)",
    )
    zl = plan.get("zl")
    if zl is not None:
        if zl["path"]:
            table.add_row(
                f"zl config {zl['path']}",
                "Will merge (backup first)" if zl["exists"] else "Will create",
                "Append agentstore block (plugin/mcp/share); permission left untouched",
            )
        else:
            table.add_row("zl config", "zl not installed", "Install zl first, or use --zl-config to specify")
        zp = plan["zl_plugin"]
        table.add_row(
            f"zl plugin {zp['path']}",
            "✅ Present" if zp["exists"] else "Will copy from plugins/opencode",
            "" if zp["exists"] else "Independent copy so opencode/zl plugin versions can diverge",
        )
    console.print(table)

    if oc.get("merged") is not None:
        console.print("\n[bold]OpenCode config merge preview:[/bold]")
        console.print_json(data=oc["merged"])
    if zl is not None and zl.get("merged") is not None:
        console.print("\n[bold]zl config merge preview:[/bold]")
        console.print_json(data=zl["merged"])


def _auto_install_service(port: int) -> bool:
    """Install/refresh the auto-start service; return True when install was attempted."""
    if svc._service_manager_available():
        try:
            svc.install(system=False, port=port, force=False)
            return True
        except typer.Exit:
            console.print(
                "[yellow]⚠️ service install skipped (see above); you can retry: agentstore service install[/yellow]"
            )
    else:
        console.print(
            "[dim]no supported service manager (container?) — service management via agentstore start/stop[/dim]"
        )
    return False


def _embedder_ready(config_path: Path, *, prefetch: bool) -> bool:
    """Check fastembed cache; custom embedder providers need no local weights."""
    try:
        status = embedder_cmd.status_for_config(config_path)
    except FileNotFoundError:
        return True
    except Exception as e:
        err.print(f"[red]\u274c Cannot check embedder config:[/red] {e}")
        raise typer.Exit(1) from e
    if not status.get("required", True):
        provider = status.get("provider")
        console.print(f"[dim]Embedder provider is {provider!r}; skipping fastembed model check.[/dim]")
        return True
    if status.get("complete"):
        return True
    if prefetch:
        console.print("[bold]fastembed model missing; downloading now...[/bold]")
        try:
            result = embedder_cmd.prefetch_for_config(config_path)
        except (ValueError, RuntimeError) as e:
            err.print(f"[red]\u274c fastembed prefetch failed:[/red] {e}")
            raise typer.Exit(1) from e
        return bool(result.get("complete"))
    console.print(
        "[yellow]\u26a0\ufe0f fastembed model is not cached \u2014 service start skipped.[/yellow]\n"
        f"   Run: [cyan]agentstore embedder prefetch[/cyan] (cache: {status.get('cache_dir')})\n"
        "   Then re-run: [cyan]agentstore setup --write[/cyan]"
    )
    return False


def _resolve_port(port: str | None) -> int:
    existing, active = svc.existing_binding() if svc._service_manager_available() else (None, False)
    try:
        return daemon.select_port(port, existing=existing, existing_active=active)
    except ValueError as e:
        err.print(f"[red]\u274c {e}[/red]")
        raise typer.Exit(2) from e


def run(
    write: bool = typer.Option(False, "--write", help="Actually execute (default preview only)"),
    check: bool = typer.Option(False, "--check", help="Validate only, no modification"),
    opencode_config: str = typer.Option(None, "--opencode-config", help="opencode.json path (default auto-detect)"),
    agent: str = typer.Option("opencode", "--agent", help="Coding agent to configure: opencode | zl | codex | all"),
    zl_config: str = typer.Option(None, "--zl-config", help="zhanlu.json path (default ~/.config/zhanlu/zhanlu.json)"),
    port: str = typer.Option(
        None, "--port", help="Service port or 'auto' (default: existing service port > last used > free port)"
    ),
    prefetch: bool = typer.Option(False, "--prefetch", help="Download missing fastembed weights before service start"),
):
    """Setup wizard: generate ~/.agentstore config + merge agent plugin config (auto-backup before modify)"""
    selected_port = _resolve_port(port)
    if agent == "codex":
        from agentstore_cli.commands import codex_setup

        codex_setup.setup_codex(write=write, port=selected_port)
        if write:
            cy = _state_dir() / "config.yaml"
            if _embedder_ready(cy, prefetch=prefetch):
                _auto_install_service(selected_port)
        return
    if agent not in ("opencode", "zl", "all"):
        err.print(f"[red]Unknown --agent: {agent} (expected opencode | zl | codex | all)[/red]")
        raise typer.Exit(2)
    cwd = Path.cwd()
    oc_path = _find_opencode_config(cwd, opencode_config) if agent in ("opencode", "all") else None
    zl_path = _find_zl_config(zl_config) if agent in ("zl", "all") else None
    plan = _gather_plan(
        cwd,
        oc_path,
        zl_path,
        include_zl=agent in ("zl", "all"),
        port=selected_port,
    )

    if check:
        _print_plan(plan)
        problems = []
        if not plan["credentials"]["filled"]:
            problems.append("Credentials not filled AK/SK (edit ~/.agentstore/config.yaml storage.s3 section)")
        cy = plan["config_yaml"]["path"]
        if cy.exists():
            try:
                emb = embedder_cmd.status_for_config(cy)
                if emb.get("required") and not emb.get("complete"):
                    problems.append("fastembed model not cached (run: agentstore embedder prefetch)")
            except Exception as e:
                problems.append(f"embedder configuration check failed: {e}")
        if agent in ("opencode", "all"):
            if not plan["plugin"]["exists"]:
                problems.append("Plugin directory missing")
            if not plan["opencode"]["path"]:
                problems.append("opencode.json not found")
        if agent in ("zl", "all"):
            if not plan["zl"]["path"]:
                problems.append("zl not installed (~/.zhanlu/bin/zl missing); use --zl-config to specify config")
            elif not plan["plugin"]["exists"] and not plan["zl_plugin"]["exists"]:
                problems.append("No plugin source: neither plugins/opencode nor plugins/zhanlu present")
        if problems:
            err.print("[red]Validation failed: [/red]" + "; ".join(problems))
            raise typer.Exit(1)
        console.print("[green]✅ Validation passed[/green]")
        return

    if not write:
        _print_plan(plan)
        console.print("\n[bold]Confirm then execute: [cyan]agentstore setup --write[/cyan][/bold]")
        return

    # --write actual execution
    _state_dir().mkdir(exist_ok=True)

    # 1. config.yaml (don't overwrite; credentials maintained here, exports no longer created)
    cy = plan["config_yaml"]["path"]
    if not cy.exists():
        cy.write_text(_template("config.yaml"), encoding="utf-8")
        console.print(f"[green]✅ Created {cy} (edit storage.s3 / llm.config sections to fill credentials)[/green]")
    else:
        console.print(f"Config exists, keeping: {cy}")
    if plan["exports_exists"]:
        console.print("[dim]Detected ~/.agentstore/exports (kept and takes priority over config.yaml literals)[/dim]")

    # Fail closed before touching ports/clients: a custom embedder continues normally,
    # while missing fastembed weights must not leave MCP/port files pointing at a stopped service.
    embedder_ready = _embedder_ready(cy, prefetch=prefetch)
    if not embedder_ready:
        return
    daemon.port_file().parent.mkdir(parents=True, exist_ok=True)
    daemon.port_file().write_text(str(selected_port))

    # 2. Merge OpenCode config (auto-backup old config)
    if agent in ("opencode", "all"):
        if oc_path:
            backup = _backup(oc_path)
            if backup:
                console.print(f"Old config backed up → {backup}")
            merged = plan["opencode"].get("merged") or _merge_opencode({})
            oc_path.parent.mkdir(parents=True, exist_ok=True)
            oc_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            console.print(f"[green]✅ OpenCode config merged: {oc_path}[/green]")
        else:
            err.print(
                "[yellow]⚠️ opencode.json not found, OpenCode config merge skipped (use --opencode-config to specify)[/yellow]"
            )
        # Marker backfill is independent of config merge (plugin dir may exist without opencode.json)
        if _ensure_agent_marker(_plugin_dir(), _opencode_spec()["marker"]):
            console.print(f"[dim]agent marker written: {_plugin_dir()}/.agentstore-agent (opencode)[/dim]")

    # 2b. zl (Zhanlu CLI): provision the dedicated plugin copy, then merge zhanlu.json
    if agent in ("zl", "all") and plan.get("zl") is not None:
        zl = plan["zl"]
        zp = plan["zl_plugin"]
        if zl["path"] is None:
            err.print("[yellow]⚠️ zl not installed, zl config merge skipped (install zl first)[/yellow]")
        else:
            if not zp["exists"]:
                if plan["plugin"]["exists"]:
                    shutil.copytree(_plugin_dir(), zp["path"])
                    console.print(f"[green]✅ zl plugin copied: {_plugin_dir()} → {zp['path']}[/green]")
                else:
                    err.print(
                        "[yellow]⚠️ zl plugin missing and no source to copy from "
                        "(install plugins/opencode first via install.sh)[/yellow]"
                    )
            if zp["path"].exists() and not (zp["path"] / "package.json").exists():
                err.print(
                    f"[yellow]⚠️ zl plugin dir {zp['path']} looks incomplete (no package.json) — "
                    "agent marker skipped, memories from zl would fall back to source=opencode[/yellow]"
                )
            if _ensure_agent_marker(zp["path"], _zl_spec()["marker"]):
                console.print(f"[dim]agent marker written: {zp['path']}/.agentstore-agent (zl)[/dim]")
            backup = _backup(zl["path"]) if zl["exists"] else None
            if backup:
                console.print(f"Old zl config backed up → {backup}")
            zl_merged = zl.get("merged") or _merge_zl({})
            zl["path"].parent.mkdir(parents=True, exist_ok=True)
            zl["path"].write_text(json.dumps(zl_merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            console.print(f"[green]✅ zl config merged: {zl['path']}[/green]")
            # Plan B (pland #37): disable zl native kmem — AgentStore takes over zl memory.
            # Raw sessions (zhanlu.db) untouched; original state backed up and restored on uninstall.
            # Failure must not abort setup: kmem disable is independently re-runnable.
            # Declared via the spec's governance.on_setup hook (pland #36 T5).
            try:
                disabled = _ai.run_governance(_zl_spec(), "on_setup") or []
            except Exception as e:
                err.print(f"[yellow]⚠️ kmem disable failed ({e}) — re-run later: agentstore kmem disable[/yellow]")
                disabled = []
            if disabled:
                console.print(
                    f"[green]✅ zl native memory (kmem) disabled for {len(disabled)} project(s) "
                    f"(backup → ~/.agentstore/kmem-disabled.json, restored on uninstall)[/green]"
                )

    # 3. Auto-install auto-start service (embedder cache was verified above)
    service_started = _auto_install_service(selected_port)

    # 4. Wait for readiness so "started" means the API is actually reachable.
    if service_started and plan["credentials"]["filled"]:
        console.print(f"[dim]Waiting for AgentStore health on port {selected_port}...[/dim]")
        if daemon.wait_agentstore_ready(selected_port, timeout=60):
            console.print(f"[green]\u2705 AgentStore is ready on http://127.0.0.1:{selected_port}[/green]")
        else:
            err.print(
                f"[yellow]\u26a0\ufe0f Service did not become ready within 60s.[/yellow]\n"
                f"   Check: systemctl --user status agentstore\n"
                f"   Then:  agentstore doctor\n"
                f"   Port:  {selected_port}"
            )

    # 5. Validation reminders
    if not plan["credentials"]["filled"]:
        console.print(
            f"\n[yellow]⚠️ Next step: edit {cy}, fill bucket AK/SK in storage.s3 section, "
            f"fill gateway key in llm.config section, then start the service "
            f"(agentstore service install / agentstore start)[/yellow]"
        )
    elif not plan["plugin"]["exists"]:
        console.print(f"\n[yellow]⚠️ Plugin missing: copy release package plugins/opencode to {_plugin_dir()}[/yellow]")
    else:
        console.print("\n[green]✅ Setup complete. Next: agentstore doctor[/green]")
    console.print(
        f"[dim]Service port: {selected_port}. If OpenCode/zl is already running, fully restart it "
        f"so the plugin/MCP reconnect. AGENTSTORE_URL is only needed for raw MCP clients.[/dim]"
    )
