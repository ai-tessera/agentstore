"""zl native memory (kmem) disable/restore — Plan B of pland #37.

zl (Zhanlu CLI) ships a native memory subsystem (kmem, Kilo lineage) that distills
sessions into per-project markdown under ~/.local/share/zhanlu/memory/<project>-<hash>/.
With AgentStore installed, both systems would double-distill (double LLM cost, two
memory stores). Plan B: disable kmem while AgentStore manages zl memory, restore on
uninstall (transparent-removal symmetry with OpenCode).

Mechanism (binary-verified):
- state.json per project: {"enabled": true, "autoInject": true, "autoConsolidate": true, ...}
  enabled=false stops both consolidation and injection; raw sessions (zhanlu.db) untouched.
- No global config/env switch exists (zhanlu.json has no memory key; only ZL_MEMORY_DEBUG),
  and NEW projects scaffold state.json with enabled=true — so disabling is a repeatable
  operation (`agentstore kmem disable`), not a one-shot. Documented in the user manual.

Original state is backed up to ~/.agentstore/kmem-disabled.json (manifest) so uninstall
can restore exactly what was changed (stats fields in live state.json are preserved).
"""

import json
import os
from datetime import datetime
from pathlib import Path

import typer
from rich.console import Console

from agentstore_cli.client import make_table

console = Console()
err = Console(stderr=True)

app = typer.Typer(help="Manage zl native memory (kmem) disable/restore")

_MANIFEST = "kmem-disabled.json"
# Fields we flip on disable and restore on enable (everything else in state.json untouched)
_MANAGED_FIELDS = ("enabled", "autoInject", "autoConsolidate")


def _memory_root() -> Path:
    return Path.home() / ".local" / "share" / "zhanlu" / "memory"


def _manifest_path() -> Path:
    return Path.home() / ".agentstore" / _MANIFEST


def _default_manifest() -> dict:
    return {"version": 1, "disabled_at": None, "projects": {}}


def _load_manifest() -> dict:
    """Manifest tolerant to corruption: unparseable or non-dict JSON, or a dict whose
    "projects" is not a dict, all fall back to an empty manifest (never crash callers)."""
    p = _manifest_path()
    if not p.exists():
        return _default_manifest()
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return _default_manifest()
    if not isinstance(m, dict) or not isinstance(m.get("projects"), dict):
        return _default_manifest()
    return m


def _read_state(state_path: Path) -> dict | None:
    """Read a project state.json; None when missing/corrupt/non-dict (caller skips)."""
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return state if isinstance(state, dict) else None


def _atomic_write_json(path: Path, obj: dict):
    """Crash-safe JSON write: tmp file + os.replace (no torn state.json/manifest)."""
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _save_manifest(m: dict):
    p = _manifest_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(p, m)


def _scan() -> list[dict]:
    """All kmem project states: [{folder, path, display, enabled, managed}]"""
    root = _memory_root()
    out = []
    if not root.exists():
        return out
    manifest = _load_manifest()
    for state_path in sorted(root.glob("*/state.json")):
        state = _read_state(state_path)
        if state is None:
            continue
        folder = state_path.parent.name
        display = folder
        try:
            m = json.loads((state_path.parent / "manifest.json").read_text(encoding="utf-8"))
            display = m.get("display") or folder
        except Exception:
            pass
        out.append(
            {
                "folder": folder,
                "display": display,
                "path": state_path,
                "enabled": bool(state.get("enabled", False)),
                "managed": folder in manifest.get("projects", {}),
            }
        )
    return out


def disable_projects(projects: list[dict] | None = None) -> list[str]:
    """Disable kmem for projects (default: all enabled ones). Returns disabled folder names.

    Idempotent: already-disabled projects are skipped; original managed fields are backed
    up to the manifest only on first disable (later re-disables never clobber the backup).
    Write order is crash-safe: ALL backups are persisted to the manifest BEFORE any
    state.json is flipped — a kill mid-run can never leave a flipped project without
    a backup to restore from.
    """
    if projects is None:
        projects = [p for p in _scan() if p["enabled"]]
    targets = [p for p in projects if p["enabled"]]
    if not targets:
        return []
    # Phase 1: persist backups first (first disable wins — never clobber an existing backup)
    manifest = _load_manifest()
    for p in targets:
        if p["folder"] not in manifest["projects"]:
            state = _read_state(p["path"]) or {}
            manifest["projects"][p["folder"]] = {
                "display": p["display"],
                "original": {k: state.get(k) for k in _MANAGED_FIELDS},
            }
    manifest["disabled_at"] = datetime.now().isoformat(timespec="seconds")
    _save_manifest(manifest)
    # Phase 2: flip managed fields (re-read each state to minimize the race with zl's writer)
    disabled = []
    for p in targets:
        state = _read_state(p["path"])
        if state is None:
            continue
        for k in _MANAGED_FIELDS:
            state[k] = False
        _atomic_write_json(p["path"], state)
        disabled.append(p["folder"])
    return disabled


def restore_projects() -> list[str]:
    """Restore kmem fields from the manifest backup. Returns restored folder names.

    Only restores the three managed fields; live stats/capture settings in state.json
    are preserved. Manifest entries whose state.json disappeared OR is corrupt are
    dropped (corrupt state will be re-scaffolded by zl itself with native defaults —
    the same state as a fresh project, so dropping the backup restores native behavior).
    """
    manifest = _load_manifest()
    restored = []
    remaining = dict(manifest.get("projects", {}))
    for folder, entry in list(remaining.items()):
        state_path = _memory_root() / folder / "state.json"
        if not state_path.exists():
            del remaining[folder]  # Project memory dir gone (user deleted/zl reset) — nothing to restore
            continue
        state = _read_state(state_path)
        if state is None:
            del remaining[folder]  # Corrupt state: zl re-scaffolds native defaults; drop stale backup
            continue
        original = (entry.get("original") if isinstance(entry, dict) else None) or {}
        for k in _MANAGED_FIELDS:
            if k in original:
                state[k] = original[k]
        _atomic_write_json(state_path, state)
        restored.append(folder)
        del remaining[folder]
    manifest["projects"] = remaining
    if not remaining:
        manifest["disabled_at"] = None
    _save_manifest(manifest)
    return restored


@app.command("status")
def status_cmd():
    """Show kmem state per project (enabled/disabled/managed-by-agentstore)"""
    projects = _scan()
    if not projects:
        console.print("[dim]No zl kmem projects found (~/.local/share/zhanlu/memory empty)[/dim]")
        return
    table = make_table(title="zl native memory (kmem) state")
    table.add_column("Project")
    table.add_column("State", width=12)
    table.add_column("Managed", width=10)
    for p in projects:
        table.add_row(
            p["display"],
            "[green]enabled[/green]" if p["enabled"] else "[dim]disabled[/dim]",
            "agentstore" if p["managed"] else "-",
        )
    console.print(table)
    enabled = [p for p in projects if p["enabled"]]
    if enabled:
        console.print(
            f"\n[yellow]⚠️ {len(enabled)} project(s) have kmem active — double distillation with AgentStore "
            f"(double LLM cost). Disable: agentstore kmem disable[/yellow]"
        )


@app.command("disable")
def disable_cmd():
    """Disable kmem for all projects (backup first; idempotent; re-run covers new projects)"""
    disabled = disable_projects()
    if disabled:
        console.print(f"[green]✅ kmem disabled for {len(disabled)} project(s): {', '.join(disabled)}[/green]")
        console.print("[dim]Original state backed up to ~/.agentstore/kmem-disabled.json (restored on uninstall)[/dim]")
    else:
        console.print("[dim]Nothing to disable (no active kmem projects)[/dim]")
    console.print(
        "[dim]Note: zl re-activates kmem in NEW projects (no global switch exists) — "
        "re-run this command after using zl in a new project, or let setup --agent zl handle it.[/dim]"
    )


@app.command("enable")
def enable_cmd():
    """Restore kmem state from backup (what uninstall does)"""
    restored = restore_projects()
    if restored:
        console.print(f"[green]✅ kmem restored for {len(restored)} project(s): {', '.join(restored)}[/green]")
    else:
        console.print("[dim]Nothing to restore (no backup manifest or all projects already restored)[/dim]")
