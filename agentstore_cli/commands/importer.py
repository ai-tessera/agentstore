"""agentstore import opencode: import agent history sessions to AgentStore (memory inference)

Default preview (no import), --write executes. Idempotent: state file tracks imported sessions, auto-skip on re-run.
Supports opencode and zl agents (same REST API, different serve ports). Use --agent zl for zl import.
"""

import json
import time
from pathlib import Path

import httpx
import typer
from rich.console import Console

from agentstore_cli.client import ApiError, Client, make_table

console = Console()
err = Console(stderr=True)
STATE_FILE_BASE = Path.home() / ".agentstore" / "import"
STATE_FILE = STATE_FILE_BASE.with_name("import-opencode.json")  # backward compat
KEEP_ROLES = {"user", "assistant"}
CHUNK = 50  # max messages per request


def _state_file(agent: str) -> Path:
    if agent == "opencode":
        return STATE_FILE
    return STATE_FILE_BASE.with_name(f"{STATE_FILE_BASE.name}-{agent}.json")


def _load_state(agent: str) -> dict:
    try:
        return json.loads(_state_file(agent).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_state(agent: str, state: dict):
    _state_file(agent).parent.mkdir(exist_ok=True)
    _state_file(agent).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _fetch_sessions(opencode_url: str, directory: str) -> list[dict]:
    resp = httpx.get(f"{opencode_url}/session", params={"directory": directory}, timeout=15)
    resp.raise_for_status()
    sessions = resp.json()
    # newest first
    return sorted(sessions, key=lambda s: -(s.get("time") or {}).get("updated", 0))


def _fetch_messages(opencode_url: str, directory: str, sid: str) -> list[dict]:
    resp = httpx.get(
        f"{opencode_url}/session/{sid}/message",
        params={"directory": directory},
        timeout=30,
    )
    resp.raise_for_status()
    raw = resp.json()
    messages = []
    for m in raw:
        role = (m.get("info") or {}).get("role")
        if role not in KEEP_ROLES:
            continue
        texts = [p.get("text", "") for p in (m.get("parts") or []) if p.get("type") == "text" and p.get("text")]
        content = "\n".join(t for t in texts if t).strip()
        if content:
            messages.append({"role": role, "content": content})
    return messages


def _discover_projects(opencode_url: str) -> list[str]:
    """GET /project to list all known project directories (opencode project registry is global storage)"""
    resp = httpx.get(f"{opencode_url}/project", timeout=10)
    resp.raise_for_status()
    dirs = []
    for p in resp.json():
        d = p.get("worktree") or p.get("path") or ""
        if d and d != "/":
            dirs.append(d)
    return dirs


def _import_directory(
    opencode_url: str,
    directory: str,
    write: bool,
    force: bool,
    limit: int | None,
    delay: float,
    url: str | None,
    timeout: float,
    state: dict,
    agent: str,
) -> dict:
    """Single directory import full flow (preview/execute), returns {"todo": N, "imported": N, "skipped": N, "failed": [...]}"""
    # 1. Fetch session list
    sessions = _fetch_sessions(opencode_url, directory)
    if not sessions:
        console.print(f"[dim]Directory {directory} has no sessions[/dim]")
        return {"todo": 0, "imported": 0, "skipped": 0, "failed": []}

    todo = []
    for s in sessions:
        sid = s.get("id")
        if not sid:
            continue
        if not force and sid in state:
            continue
        todo.append(s)
    if limit:
        todo = todo[:limit]

    # 2. Preview
    table = make_table(
        title=(
            f"Import plan: {directory} ({len(sessions)} sessions total, {len(todo)} pending import, "
            f"{len(sessions) - len(todo)} already imported and skipped)"
        )
    )
    table.add_column("#", width=4)
    table.add_column("Session ID", overflow="fold")
    table.add_column("Title", overflow="fold")
    for i, s in enumerate(todo[:20], 1):
        table.add_row(str(i), s.get("id", ""), (s.get("title") or "")[:40])
    if len(todo) > 20:
        table.add_row("...", f"{len(todo) - 20} more", "")
    console.print(table)

    if not todo:
        console.print(f"[green]✅ {directory} all sessions already imported (--force to re-import)[/green]")
        return {"todo": 0, "imported": 0, "skipped": 0, "failed": []}
    if not write:
        return {"todo": len(todo), "imported": 0, "skipped": 0, "failed": []}

    # 3. Execute import
    client = Client(url, timeout=timeout)  # infer goes through LLM, timeout set by --timeout (default 600)
    imported, skipped, failed = 0, 0, []
    for i, s in enumerate(todo, 1):
        sid = s["id"]
        title = (s.get("title") or "")[:30]
        try:
            messages = _fetch_messages(opencode_url, directory, sid)
            if not messages:
                skipped += 1
                console.print(f"[dim]{i}/{len(todo)} {sid} no text messages, skipping[/dim]")
                continue
            # Source real timestamps (serve returns milliseconds → seconds): import time must not be used as session
            # creation time
            s_time = s.get("time") or {}
            s_created = s_time.get("created")
            s_updated = s_time.get("updated")
            session_times = {}
            if s_created:
                session_times["session_created_at"] = s_created / 1000
            if s_updated:
                session_times["session_updated_at"] = s_updated / 1000
            # Chunked write (preserve original session_id, refs traceable)
            total_created = 0
            for off in range(0, len(messages), CHUNK):
                chunk = messages[off : off + CHUNK]
                resp = client.post(
                    f"/sessions/{sid}/messages",
                    json={
                        "user_id": "default",  # server normalizes
                        "messages": chunk,
                        "infer": True,
                        "metadata": {"source": agent, "directory": directory},
                        **session_times,
                    },
                )
                if resp.status_code >= 400:
                    raise ApiError(resp)
                total_created += resp.json().get("memories_created", 0)
            state[sid] = {"imported_at": time.time(), "messages": len(messages), "memories": total_created}
            imported += 1
            console.print(
                f"[green]{i}/{len(todo)} ✅ {sid} ({len(messages)} msgs → {total_created} memories) {title}[/green]"
            )
            _save_state(agent, state)
            if i < len(todo):
                time.sleep(delay)
        except Exception as e:
            failed.append(f"{sid}: {e}")
            err.print(f"[red]{i}/{len(todo)} ❌ {sid}: {e}[/red]")

    _save_state(agent, state)
    console.print(
        f"[bold]{directory}[/bold] import complete: success {imported}, skipped {skipped}, failed {len(failed)}"
    )
    return {"todo": len(todo), "imported": imported, "skipped": skipped, "failed": failed}


def run(
    directory: str = typer.Option(None, "--directory", "-d", help="OpenCode project directory"),
    all_projects: bool = typer.Option(
        False, "--all-projects", help="Auto-discover all projects for batch import (GET /project)"
    ),
    write: bool = typer.Option(False, "--write", help="Actually import (default preview only)"),
    force: bool = typer.Option(False, "--force", help="Re-import already imported sessions"),
    limit: int = typer.Option(None, "--limit", "-n", help="Max N sessions per directory (newest first)"),
    delay: float = typer.Option(1.0, "--delay", help="Seconds between sessions (rate-limit LLM calls)"),
    agent: str = "opencode",
    opencode_url: str = typer.Option(
        None, "--opencode-url", help="agent serve address (default: 127.0.0.1:4096 for opencode, 127.0.0.1:4097 for zl)"
    ),
    timeout: float = typer.Option(
        600.0, "--timeout", "-t", help="Single request timeout seconds (infer goes through LLM, default 600)"
    ),
    url: str = typer.Option(None, "--url", help="AgentStore service address"),
):
    """Import agent history sessions (raw messages stored to bucket + LLM memory inference, idempotent)

    Supports opencode and zl agents via --agent flag. Both use the same REST API.
    """
    if agent not in ("opencode", "zl"):
        err.print("[red]❌ --agent must be 'opencode' or 'zl'[/red]")
        raise typer.Exit(1)

    if opencode_url is None:
        opencode_url = "http://127.0.0.1:4097" if agent == "zl" else "http://127.0.0.1:4096"

    state = _load_state(agent)

    if all_projects:
        try:
            directories = _discover_projects(opencode_url)
        except httpx.HTTPError as e:
            err.print(f"[red]❌ opencode serve unreachable ({opencode_url}): {e}[/red]")
            raise typer.Exit(1)
        if not directories:
            console.print("[yellow]No projects found[/yellow]")
            return
        console.print(f"Found {len(directories)} projects: {', '.join(directories)}")
        totals = {"todo": 0, "imported": 0, "skipped": 0, "failed": []}
        for d in directories:
            try:
                r = _import_directory(opencode_url, d, write, force, limit, delay, url, timeout, state, agent)
                for k in ("todo", "imported", "skipped"):
                    totals[k] += r[k]
                totals["failed"].extend(r["failed"])
            except httpx.HTTPError as e:
                err.print(f"[red]Directory {d} fetch failed: {e}[/red]")
                totals["failed"].append(f"{d}: {e}")
        if not write:
            console.print(f"\n[bold]{totals['todo']} sessions pending import.[/bold]")
            return
        console.print(
            f"\n[bold]All projects import complete[/bold]: success {totals['imported']}, "
            f"skipped {totals['skipped']}, failed {len(totals['failed'])}"
        )
        if totals["failed"]:
            raise typer.Exit(1)
        return

    if not directory:
        err.print("[red]❌ Use -d to specify project directory, or --all-projects to auto-discover all projects[/red]")
        raise typer.Exit(1)
    try:
        r = _import_directory(opencode_url, directory, write, force, limit, delay, url, timeout, state, agent)
    except httpx.HTTPError as e:
        err.print(f"[red]❌ opencode serve unreachable ({opencode_url}): {e}[/red]")
        raise typer.Exit(1)
    if not write and r["todo"]:
        console.print(
            f"\n[bold]Confirm then execute: [cyan]agentstore import {agent} --write"
            f"{' -n ' + str(limit) if limit else ''} -d {directory}[/cyan][/bold]"
        )
    if r["failed"]:
        raise typer.Exit(1)
