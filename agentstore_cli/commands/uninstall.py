"""agentstore uninstall: revert OpenCode config merge + delete shim + clean ~/.agentstore (default keep credentials)

Design language aligned with setup: default preview only, --write actually executes.
Bucket data (memories/sessions/artifacts/knowledge) never touched — data sovereignty belongs to user,
delete bucket prefixes manually if needed.
"""

import json
import shutil
from pathlib import Path

import typer
from rich.console import Console

from agentstore_cli import daemon
from agentstore_cli.client import make_table
from agentstore_cli.commands.setup import (
    _backup,
    _find_opencode_config,
    _find_zl_config,
    _plugin_dir,
    _state_dir,
    _zl_plugin_dir,
)

console = Console()
err = Console(stderr=True)

# User assets kept during uninstall (credentials); --purge also deletes these
_KEEP_FILES = ("config.yaml", "exports")


def _reverse_merge(existing: dict) -> dict:
    """Inverse of _merge_opencode: idempotent removal of our written keys, user's other config preserved as-is.
    Descriptor-driven since pland #36 T4 (agent_specs/opencode.json)."""
    from agentstore_cli import agent_integration as _ai

    return _ai.reverse_merge_config(_ai.load_spec("opencode"), existing)


def _plugin_marker(plugin_dir: Path) -> str:
    """Home-agnostic marker for our plugin entries (stale installs may point at a drifted home prefix,
    e.g. /home/hehe/... on macOS where the live home is /Users/hehe — live incident 2026-11-23)."""
    return f"/.agentstore/plugins/{plugin_dir.name}"


def _opencode_block_present(cfg: dict) -> bool:
    if "agentstore" in (cfg.get("mcp") or {}):
        return True
    marker = _plugin_marker(_plugin_dir())
    return any(isinstance(p, str) and marker in p for p in (cfg.get("plugin") or []))


def _zl_block_present(cfg: dict) -> bool:
    if "agentstore" in (cfg.get("mcp") or {}):
        return True
    marker = _plugin_marker(_zl_plugin_dir())
    return any(isinstance(p, str) and marker in p for p in (cfg.get("plugin") or []))


def _reverse_merge_zl(existing: dict) -> dict:
    """Inverse of setup._merge_zl: remove our zl keys, keep everything else (notably permission, which
    setup never touches for zl). Descriptor-driven since pland #36 T5 (agent_specs/zl.json)."""
    from agentstore_cli import agent_integration as _ai

    return _ai.reverse_merge_config(_ai.load_spec("zl"), existing)


def _gather(purge: bool, opencode_config: str | None) -> dict:
    state = _state_dir()
    shim = Path.home() / ".local" / "bin" / "agentstore"
    oc_path = _find_opencode_config(Path.cwd(), opencode_config)
    oc_existing = None
    if oc_path and oc_path.exists():
        try:
            oc_existing = json.loads(oc_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            oc_existing = {}
    zl_path = _find_zl_config(None)
    zl_existing = None
    if zl_path and zl_path.exists():
        try:
            zl_existing = json.loads(zl_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            zl_existing = {}
    kept = [f for f in _KEEP_FILES if (state / f).exists()] if not purge else []
    # W1: read_pid only checks pid file — systemd/manual-started services misdetected as "not running" (F12 evidence);
    # status has port health fallback (managed_by=other means externally managed)
    svc = daemon.status(daemon.default_port())
    # Service-manager detection (pland #41): the systemd-only check missed launchd on macOS —
    # the app uninstaller aborted while the LaunchAgent kept respawning the service.
    from agentstore_cli.commands import service as svc_mod

    manager = None
    if svc_mod._launchd_available() and svc_mod._plist_path().exists():
        manager = "launchd"
    elif svc_mod._systemd_available() and (svc_mod._unit_dir(False) / svc_mod.UNIT_NAME).exists():
        manager = "systemd"
    return {
        "service_pid": svc["pid"],
        "service_running": svc["running"],
        "managed_by": svc["managed_by"],
        "service_manager": manager,
        "opencode_path": oc_path,
        "opencode_present": bool(oc_existing is not None and _opencode_block_present(oc_existing)),
        "opencode_existing": oc_existing,
        "zl_path": zl_path,
        "zl_present": bool(zl_existing is not None and _zl_block_present(zl_existing)),
        "zl_existing": zl_existing,
        "shim": shim if shim.exists() else None,
        "state": state,
        "state_exists": state.exists(),
        "kept": kept,
        "purge": purge,
    }


def _print_plan(plan: dict):
    table = make_table(title="agentstore uninstall execution plan (preview, no files modified)")
    table.add_column("Item", overflow="fold")
    table.add_column("Action", width=16)
    table.add_column("Detail", overflow="fold")

    manager = plan.get("service_manager")
    if manager == "launchd":
        svc_action, svc_note = "Will uninstall LaunchAgent", "launchctl bootout + remove plist"
    elif manager == "systemd":
        svc_action, svc_note = "Will uninstall unit", "systemctl disable --now + remove unit file"
    else:
        svc_action = "Will stop" if plan["service_running"] else "Not running"
        svc_note = (
            f"pid={plan['service_pid']}"
            if plan["service_pid"]
            else ("Externally managed (manual start), will guide to stop first" if plan["service_running"] else "")
        )
    table.add_row(
        "AgentStore service",
        svc_action,
        svc_note,
    )
    if plan["opencode_path"]:
        table.add_row(
            f"OpenCode config {plan['opencode_path']}",
            "Will remove agentstore block (backup first)" if plan["opencode_present"] else "No agentstore block, skip",
            "Keys written by setup in mcp/plugin/share/permission",
        )
    else:
        table.add_row("OpenCode config", "Not found, skip", "--opencode-config can specify")
    if plan["zl_path"] and plan["zl_path"].exists():
        table.add_row(
            f"zl config {plan['zl_path']}",
            "Will remove agentstore block (backup first)" if plan["zl_present"] else "No agentstore block, skip",
            "Keys written by setup --agent zl in mcp/plugin/share (permission untouched)",
        )
    table.add_row(
        f"CLI shim {plan['shim'] or '~/.local/bin/agentstore'}",
        "Will delete" if plan["shim"] else "Not found, skip",
        "",
    )
    if plan["state_exists"]:
        kept_note = (
            f"Keep: {', '.join(plan['kept'])}" if plan["kept"] else ("Delete all (--purge)" if plan["purge"] else "")
        )
        table.add_row(
            f"State directory {plan['state']}",
            "Will clean" + (" (including credentials)" if plan["purge"] else ""),
            kept_note or "runtime/plugins/logs/pid, etc.",
        )
    else:
        table.add_row(f"State directory {plan['state']}", "Not found, skip", "")
    table.add_row(
        "Bucket data",
        "Untouched",
        "Memories/sessions/artifacts/knowledge preserved; delete bucket prefixes manually if needed",
    )
    console.print(table)


def run(
    write: bool = typer.Option(False, "--write", help="Actually execute (default preview only)"),
    purge: bool = typer.Option(False, "--purge", help="Also delete config.yaml/exports credential files"),
    opencode_config: str = typer.Option(None, "--opencode-config", help="opencode.json path (default auto-detect)"),
    agent: str = typer.Option(None, "--agent", help="Unintegrate one agent only: codex (default: full uninstall)"),
):
    """Uninstall AgentStore (default preview only; bucket data untouched)"""
    if not isinstance(agent, (str, type(None))):
        agent = None  # direct call without the option (typer OptionInfo default)
    if agent == "codex":
        from agentstore_cli.commands import codex_setup

        codex_setup.uninstall_codex(write=write)
        return
    if agent is not None:
        err.print(f"[red]Unknown --agent: {agent} (only 'codex' supported for single-agent uninstall)[/red]")
        raise typer.Exit(2)
    plan = _gather(purge, opencode_config)

    if not write:
        _print_plan(plan)
        console.print("\n[bold]Confirm then execute: [cyan]agentstore uninstall --write[/cyan][/bold]")
        return

    # 1. Stop service. Service-manager-managed units are uninstalled directly here (W1 fix: previously
    # the preview misreported a running systemd service as "not running", and uninstall aborted requiring
    # manual stop; pland #41 extended the same direct handling to launchd on macOS — previously
    # systemd-only, so macOS uninstalls aborted while the LaunchAgent kept respawning the service).
    from agentstore_cli.commands import service as svc

    if plan.get("service_manager") == "launchd":
        svc.uninstall(system=False)  # launchctl bootout + remove plist (idempotent)
        plan["service_running"] = False  # launchd job gone; nothing left to stop below
    elif plan.get("service_manager") == "systemd":
        svc.uninstall(system=False)
        plan["service_running"] = False  # systemd unit gone; nothing left to stop below
    if plan["service_running"]:
        stopped = daemon.stop(port=daemon.default_port())
        if stopped:
            console.print(f"[green]✅ Service stopped (pid={stopped})[/green]")
        # Recheck still running (manager refused stop, externally managed, etc.) → abort: otherwise would delete
        # runtime under a live process — process survives via deleted inode masking uninstall (F12 W1 evidence)
        if daemon.status(daemon.default_port())["running"]:
            hint = (
                f"launchctl bootout {svc._gui_domain()}/{svc.LAUNCHD_LABEL}"
                if svc._launchd_available()
                else "systemctl --user stop agentstore"
            )
            console.print(
                f"[red]❌ Service still running (if service-manager managed, first run {hint})"
                " — uninstall aborted, nothing modified[/red]"
            )
            raise typer.Exit(code=1)

    # 2. Revert OpenCode config merge (backup before write)
    if plan["opencode_present"] and plan["opencode_path"]:
        backup = _backup(plan["opencode_path"])
        if backup:
            console.print(f"Old config backed up → {backup}")
        restored = _reverse_merge(plan["opencode_existing"] or {})
        plan["opencode_path"].write_text(json.dumps(restored, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        console.print(f"[green]✅ OpenCode config agentstore block removed: {plan['opencode_path']}[/green]")

    # 2b. Revert zl (Zhanlu CLI) config merge
    if plan["zl_present"] and plan["zl_path"]:
        backup = _backup(plan["zl_path"])
        if backup:
            console.print(f"Old zl config backed up → {backup}")
        restored = _reverse_merge_zl(plan["zl_existing"] or {})
        plan["zl_path"].write_text(json.dumps(restored, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        console.print(f"[green]✅ zl config agentstore block removed: {plan['zl_path']}[/green]")

    # 2c. Restore zl native memory (kmem) — transparent removal: zl goes back to its native
    # memory state as if AgentStore was never installed (pland #37 Plan B counterpart).
    # Failure must not abort uninstall: kmem restore is independently re-runnable.
    # Declared via the zl spec's governance.on_uninstall hook (pland #36 T5).
    from agentstore_cli import agent_integration as _ai

    try:
        restored_kmem = _ai.run_governance(_ai.load_spec("zl"), "on_uninstall") or []
    except Exception as e:
        err.print(f"[yellow]⚠️ kmem restore failed ({e}) — re-run after uninstall: agentstore kmem enable[/yellow]")
        restored_kmem = []
    if restored_kmem:
        console.print(f"[green]✅ zl native memory (kmem) restored for {len(restored_kmem)} project(s)[/green]")

    # 3. Delete shim
    if plan["shim"]:
        plan["shim"].unlink()
        console.print(f"[green]✅ Deleted {plan['shim']}[/green]")

    # 4. Clean state directory (default keep credential files)
    state = plan["state"]
    if plan["state_exists"]:
        if plan["purge"]:
            shutil.rmtree(state)
            console.print(f"[green]✅ Deleted {state} (including credentials, --purge)[/green]")
        else:
            for child in state.iterdir():
                if child.name in _KEEP_FILES:
                    continue
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            kept = ", ".join(plan["kept"]) or "none"
            console.print(f"[green]✅ Cleaned {state} (kept: {kept})[/green]")

    console.print("\n[green]=== Uninstall complete ===[/green]")
    console.print(
        "[dim]Bucket data (memories/sessions/artifacts/knowledge) untouched; delete bucket prefixes manually if needed.[/dim]"
    )
    if not plan["purge"] and plan["kept"]:
        console.print(
            f"[dim]Credential files kept in {state} (reinstall to reuse); full delete: agentstore uninstall --write --purge[/dim]"
        )
    console.print("[dim]Reinstall: extract release package → ./install.sh[/dim]")
