"""Backup operations (internal endpoint, exposed via CLI top-level agentstore backup/restore)"""

import json
from pathlib import Path

import typer
from rich.console import Console

from agentstore_cli.client import ApiError, Client, make_table

app = typer.Typer(no_args_is_help=True)
console = Console()
err = Console(stderr=True)


def _die(e: ApiError):
    err.print(f"[red]❌ {e}[/red]")
    raise typer.Exit(1)


@app.command()
def _backup_trigger(client=None, url: str = typer.Option(None, "--url")):
    """Trigger a backup round (internal, CLI top-level agentstore backup calls this)"""
    if client is None:
        client = Client(url)
    try:
        data = client.post("/backups").json()
    except ApiError as e:
        _die(e)
    console.print(
        f"[green]✅ Backup complete[/green]: new {data.get('synced', 0)}, "
        f"skipped {data.get('skipped', 0)}, errors {len(data.get('errors', []))}"
    )
    if data.get("s3_budget_exceeded"):
        err.print(
            "[yellow]S3 budget exceeded: automatic backups are paused until UTC midnight; "
            "this manual backup was allowed[/yellow]"
        )
    for e in data.get("errors", []):
        err.print(f"[red]  - {e}[/red]")
    if data.get("errors"):
        err.print(
            "[yellow]Tip: backup depends on local opencode serve (sync.opencode_url in config.yaml, "
            "default 127.0.0.1:4096) — confirm it's running; if this machine doesn't connect to OpenCode, "
            "set sync.enabled: false[/yellow]"
        )


@app.command(name="sessions")
def list_sessions(url: str = typer.Option(None, "--url")):
    """List sessions backed up to S3 (internal)"""
    client = Client(url)
    try:
        data = client.get("/backups").json()
    except ApiError as e:
        _die(e)
    sessions = data.get("sessions", [])
    if not sessions:
        console.print("[yellow]No synced sessions yet (run agentstore backup first)[/yellow]")
        return
    table = make_table(title=f"Synced sessions ({data.get('total')})")
    table.add_column("Session ID", overflow="fold")
    table.add_column("Messages", justify="right", width=8)
    table.add_column("Synced at", width=20)
    import datetime

    for s in sessions:
        ts = s.get("synced_at")
        ts_str = datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S") if ts else "-"
        table.add_row(s.get("session_id", ""), str(s.get("messages", "-")), ts_str)
    console.print(table)


@app.command()
def export(
    session_id: str = typer.Argument(..., help="Session ID"),
    output: Path = typer.Option(None, "--output", "-o", help="Output file (default <sid>.json)"),
    url: str = typer.Option(None, "--url"),
):
    """Download session backup (internal; isomorphic to opencode export, can be opencode import)"""
    client = Client(url)
    resp = client.get(f"/backups/{session_id}")
    if resp.status_code == 404:
        err.print(f"[red]❌ Session {session_id} not synced[/red]")
        raise typer.Exit(1)
    data = resp.json()
    out = output or Path(f"{session_id}.json")
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    console.print(f"[green]✅ Exported {out} ({len(data.get('messages', []))} messages)[/green]")
    console.print(f"   Restore command: opencode import {out}")
