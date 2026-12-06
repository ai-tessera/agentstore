"""agentstore plugin — plugin lifecycle commands (pland #36 T2).

list:      inventory ~/.agentstore/plugins/* with manifest info + compatibility health
           (service version vs manifest.agentstore_min_version; host version vs
           manifest.host.constraint, enforced only when the spec's version_probe allows).
install:   copy a bundled plugin source dir into the state dir, stamp the agent marker
           and the .agentstore-plugin.json manifest (install.sh delegates here, T6).
uninstall: per-agent unintegration — descriptor reverse-merge of the agent config,
           governance on_uninstall hook (e.g. zl kmem restore), plugin dir removal.
           Preview by default, --write executes (same contract as agentstore uninstall).
"""

import json
import shutil
from pathlib import Path

import httpx
import typer
from rich.console import Console

from agentstore_cli import __version__
from agentstore_cli import agent_integration as _ai
from agentstore_cli import plugin_manifest as pm
from agentstore_cli.client import make_table
from agentstore_cli.commands.setup import _backup, _ensure_agent_marker

console = Console()
err = Console(stderr=True)

app = typer.Typer(help="Plugin lifecycle (list/install/uninstall)")


def _plugins_root() -> Path:
    return Path.home() / ".agentstore" / "plugins"


def _service_version(timeout: float = 2.0) -> str | None:
    """Version string from GET /health; None when the service is unreachable or the body is unexpected."""
    from agentstore_cli import daemon

    try:
        resp = httpx.get(f"http://127.0.0.1:{daemon.default_port()}/health", timeout=timeout)
        data = resp.json()
    except Exception:
        return None
    return data.get("version") if resp.status_code == 200 and isinstance(data, dict) else None


def _read_package_name_version(plugin_dir: Path) -> tuple[str | None, str | None]:
    try:
        pkg = json.loads((plugin_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, None
    name = pkg.get("name") if isinstance(pkg.get("name"), str) else None
    version = pkg.get("version") if isinstance(pkg.get("version"), str) else None
    return name, version


def _read_marker(plugin_dir: Path) -> str | None:
    try:
        value = (plugin_dir / ".agentstore-agent").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _resolve_spec(plugin_dir: Path, manifest: dict | None, marker: str | None):
    """Map a plugin dir to its agent spec: manifest host.agent > marker > plugin_dir name."""
    candidates = []
    if isinstance(manifest, dict):
        host = manifest.get("host")
        if isinstance(host, dict) and isinstance(host.get("agent"), str):
            candidates.append(host["agent"])
    if marker:
        candidates.append(marker)
    candidates.append(None)  # dir-name fallback below
    for agent in candidates:
        if agent is None:
            for name in _ai.list_agents():
                spec = _ai.load_spec(name)
                if _ai.plugin_dir(spec).name == plugin_dir.name:
                    return spec
            return None
        try:
            return _ai.load_spec(agent)
        except KeyError:
            continue
    return None


def _service_compat(manifest: dict | None, service_version: str | None) -> str:
    if not isinstance(manifest, dict) or not manifest.get("agentstore_min_version"):
        return "[dim]unknown[/dim]"
    minimum = manifest["agentstore_min_version"]
    if service_version is None:
        return "[dim]service unreachable[/dim]"
    ok = pm.satisfies(service_version, f">={minimum}")
    if ok is True:
        return f"[green]ok (service {service_version})[/green]"
    if ok is False:
        return f"[red]BLOCKED: service {service_version} < min {minimum}[/red]"
    return f"[yellow]unparsable service version {service_version!r}[/yellow]"


def _host_compat(manifest: dict | None, spec: dict | None) -> str:
    host = (manifest or {}).get("host") if isinstance(manifest, dict) else None
    constraint = host.get("constraint") if isinstance(host, dict) else None
    if not constraint:
        return "[dim]unknown[/dim]"
    if spec is None:
        return "[dim]no descriptor[/dim]"
    probe = spec.get("version_probe") or {}
    version = _ai.probe_host_version(spec)
    if version is None:
        return "[dim]host not detected[/dim]"
    if not probe.get("constraint_enforced", False):
        # Reserved for future hosts whose probe cannot yield a checkable version —
        # the constraint is then documented in the manifest but not machine-enforced
        return f"[dim]{version} (constraint {constraint} not enforced)[/dim]"
    ok = pm.satisfies(version, constraint)
    if ok is True:
        return f"[green]ok ({version})[/green]"
    if ok is False:
        return f"[red]MISMATCH: {version} outside {constraint}[/red]"
    return f"[yellow]unparsable host version {version!r}[/yellow]"


@app.command("list")
def list_cmd():
    """Inventory installed plugins with manifest info and compatibility health."""
    root = _plugins_root()
    dirs = sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []
    if not dirs:
        console.print(f"[dim]No plugins installed under {root}[/dim]")
        return
    service_version = _service_version()
    table = make_table(title=f"AgentStore plugins ({root})")
    table.add_column("Directory")
    table.add_column("Package@version", overflow="fold")
    table.add_column("Agent", width=10)
    table.add_column("Source", overflow="fold")
    table.add_column("Service compat", overflow="fold")
    table.add_column("Host compat", overflow="fold")
    for d in dirs:
        manifest = pm.read_manifest(d)
        pkg_name, pkg_version = _read_package_name_version(d)
        marker = _read_marker(d)
        spec = _resolve_spec(d, manifest, marker)
        if manifest is None:
            pkg_text = f"{pkg_name or '?'}@{pkg_version or '?'}"
            agent_text = marker or (spec or {}).get("marker") or "?"
            source_text = "[dim]legacy (no manifest)[/dim]"
        else:
            pkg_text = f"{manifest.get('name', pkg_name or '?')}@{manifest.get('version', pkg_version or '?')}"
            host = manifest.get("host") if isinstance(manifest.get("host"), dict) else {}
            agent_text = host.get("agent") or marker or "?"
            source_text = str(manifest.get("source") or "?")
        table.add_row(
            d.name,
            pkg_text,
            str(agent_text),
            source_text,
            _service_compat(manifest, service_version),
            _host_compat(manifest, spec),
        )
    console.print(table)
    if service_version is None:
        console.print("[dim]Service unreachable — compat checks against a live service are skipped/degraded[/dim]")


@app.command("install")
def install_cmd(
    agent: str = typer.Argument(..., help="Agent name with a descriptor (opencode | zl)"),
    from_dir: Path = typer.Option(..., "--from", help="Bundled plugin source dir (release package plugins/<name>)"),
    force: bool = typer.Option(False, "--force", help="Replace an existing plugin directory"),
):
    """Install a bundled plugin: copy + agent marker + .agentstore-plugin.json manifest."""
    try:
        spec = _ai.load_spec(agent)
    except KeyError:
        err.print(f"[red]Unknown agent: {agent} (have descriptors for: {', '.join(_ai.list_agents())})[/red]")
        raise typer.Exit(2)
    src = from_dir.resolve()
    name, version = _read_package_name_version(src)
    if name is None or version is None:
        err.print(f"[red]Source {src} is not a plugin directory (package.json with name+version required)[/red]")
        raise typer.Exit(2)
    dest = _ai.plugin_dir(spec)
    if dest.exists():
        if not force:
            err.print(f"[red]{dest} already exists — use --force to replace[/red]")
            raise typer.Exit(2)
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dest)
    console.print(f"[green]✅ plugin copied: {src} → {dest}[/green]")
    if _ensure_agent_marker(dest, spec["marker"]):
        console.print(f"[dim]agent marker written: {dest}/.agentstore-agent ({spec['marker']})[/dim]")
    manifest = pm.make_manifest(
        name=name,
        version=version,
        source=f"bundled:{__version__}",
        agentstore_min_version=__version__,
        host_agent=agent,
        host_constraint=spec.get("host_constraint") or pm.HOST_CONSTRAINT,
    )
    pm.write_manifest(dest, manifest)
    console.print(f"[green]✅ manifest written: {dest / pm.MANIFEST_NAME} ({name}@{version})[/green]")
    if not (dest / "node_modules").exists():
        console.print(
            f"[yellow]⚠️ node_modules not bundled in source — run: cd {dest} && bun install "
            "(or npm install); a release built with bundled dependencies skips this step[/yellow]"
        )


@app.command("uninstall")
def uninstall_cmd(
    agent: str = typer.Argument(..., help="Agent name with a descriptor (opencode | zl)"),
    write: bool = typer.Option(False, "--write", help="Actually execute (default preview only)"),
    keep_dir: bool = typer.Option(False, "--keep-dir", help="Keep the plugin directory"),
    config: str = typer.Option(None, "--config", help="Agent config path (default auto-detect)"),
):
    """Unintegrate one agent: reverse-merge its config, run governance restore, remove the plugin dir."""
    try:
        spec = _ai.load_spec(agent)
    except KeyError:
        err.print(f"[red]Unknown agent: {agent} (have descriptors for: {', '.join(_ai.list_agents())})[/red]")
        raise typer.Exit(2)
    cfg_path = _ai.find_config(spec, config)
    cfg_existing = None
    if cfg_path and cfg_path.exists():
        try:
            cfg_existing = json.loads(cfg_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cfg_existing = {}
    dest = _ai.plugin_dir(spec)
    governance = (spec.get("governance") or {}).get("on_uninstall")

    table = make_table(title=f"agentstore plugin uninstall {agent} (preview, no files modified)")
    table.add_column("Item", overflow="fold")
    table.add_column("Action", overflow="fold")
    table.add_row(
        f"Agent config {cfg_path or '(not found)'}",
        "Reverse-merge agentstore keys (backup first)" if cfg_existing is not None else "Not found, skip",
    )
    table.add_row("Governance", governance or "(none declared)")
    dir_action = "Keep (--keep-dir)" if keep_dir else ("Will delete" if dest.exists() else "Not found, skip")
    table.add_row(f"Plugin dir {dest}", dir_action)
    console.print(table)
    if not write:
        console.print(f"\n[bold]Confirm then execute: [cyan]agentstore plugin uninstall {agent} --write[/cyan][/bold]")
        return

    if cfg_existing is not None and cfg_path:
        backup = _backup(cfg_path)
        if backup:
            console.print(f"Old config backed up → {backup}")
        restored = _ai.reverse_merge_config(spec, cfg_existing)
        cfg_path.write_text(json.dumps(restored, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        console.print(f"[green]✅ {agent} config agentstore block removed: {cfg_path}[/green]")
    if governance:
        try:
            result = _ai.run_governance(spec, "on_uninstall")
        except Exception as e:
            err.print(f"[yellow]⚠️ governance {governance} failed ({e}) — re-run manually[/yellow]")
            result = None
        if result:
            console.print(f"[green]✅ governance {governance}: {result}[/green]")
    if not keep_dir and dest.exists():
        shutil.rmtree(dest)
        console.print(f"[green]✅ Deleted {dest}[/green]")
    console.print(f"\n[green]=== plugin uninstall {agent} complete ===[/green]")
