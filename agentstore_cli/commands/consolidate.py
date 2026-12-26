"""Consolidation commands: consolidate status / trigger / retry (p6)"""

import datetime
import time

import typer
from rich.console import Console

from agentstore_cli.client import ApiError, Client, make_table

app = typer.Typer(no_args_is_help=True)
console = Console()
err = Console(stderr=True)


def _die(e: ApiError):
    err.print(f"[red]❌ {e}[/red]")
    raise typer.Exit(1)


@app.command(name="status")
def status(url: str = typer.Option(None, "--url")):
    """View consolidation status (pending/done/failed/next run estimate)"""
    client = Client(url)
    try:
        d = client.get("/consolidate/status").json()
    except ApiError as e:
        _die(e)
    if not d.get("enabled"):
        console.print("[yellow]Consolidation service disabled[/yellow]")
        return
    by_status = d.get("by_status") or {}
    done = by_status.get("done", 0)
    failed = by_status.get("failed", 0)
    retry = by_status.get("retry", 0)
    console.print("[bold]Consolidation status[/bold]")
    s3_budget = d.get("s3_budget") or {}
    if s3_budget.get("exceeded"):
        dims = ", ".join(s3_budget.get("exceeded_dimensions") or [])
        console.print(
            f"  [yellow]S3 budget exceeded ({dims}): automatic rounds paused; "
            "manual trigger/retry still allowed until UTC midnight[/yellow]"
        )
    console.print(
        f"  Pending: {d.get('pending', 0)} sessions | Done: {done} | Retrying: {retry} | Permanently failed: {failed}"
    )
    totals = d.get("totals") or {}
    console.print(f"  Cumulative: {totals.get('runs', 0)} rounds / {totals.get('episodes', 0)} episodes")
    rules = d.get("rules") or {}
    if rules.get("enabled"):
        bp = rules.get("by_polarity") or {}
        superseded = rules.get("superseded", 0)
        console.print(
            f"  Rules: {rules.get('total', 0)}"
            f" (success patterns {bp.get('positive', 0)} / warnings {bp.get('warning', 0)}"
            f" / recovery paths {bp.get('recovery', 0)})"
            + (f" [dim]+ {superseded} retired (consolidate gc cleanup)[/dim]" if superseded else "")
        )
    tasks = d.get("tasks") or {}
    if tasks.get("enabled"):
        console.print(f"  Tasks: {tasks.get('active', 0)} in progress (checkpoint resume cards)")
    running = d.get("running")
    if running:
        trigger = "manual" if running.get("trigger") == "manual" else "auto"
        phase = running.get("phase", "?")
        started = datetime.datetime.fromtimestamp(running.get("started_at", 0)).strftime("%H:%M:%S")
        if phase == "episodes":
            console.print(
                f"  [cyan]⏳ Consolidating ({trigger} trigger, started {started}): "
                f"episodes {running.get('processed', 0)}/{running.get('total', 0)}"
                f" → {running.get('session_id') or '-'}[/cyan]"
            )
        else:
            phase_label = {"starting": "startup", "rules": "rule generalization", "tasks": "task snapshots"}.get(
                phase, phase
            )
            console.print(
                f"  [cyan]⏳ Consolidating ({trigger} trigger, started {started}): {phase_label} phase[/cyan]"
            )
    last_run = d.get("last_run")
    if last_run:
        when = datetime.datetime.fromtimestamp(last_run).strftime("%m-%d %H:%M:%S")
        trigger = d.get("last_trigger")
        trigger_label = {"manual": "manual", "auto": "auto"}.get(trigger, "")
        suffix = f" ({trigger_label} trigger)" if trigger_label else ""
        console.print(f"  Last run: {when}{suffix}")
    console.print(f"  Next run: {d.get('next_run', '-')}")
    failures = d.get("failures") or []
    if failures:
        table = make_table(title="Failures (top 20)")
        table.add_column("Session", overflow="fold")
        table.add_column("Status", width=8)
        table.add_column("Retries", justify="right", width=6)
        for f in failures:
            table.add_row(f.get("session_id", ""), f.get("status", ""), str(f.get("retries", 0)))
        console.print(table)


_PHASE_LABELS = {
    "starting": "startup",
    "episodes": "episode extraction",
    "rules": "rule generalization",
    "tasks": "task snapshots",
}


def _progress_line(running: dict) -> str:
    trigger = "manual" if running.get("trigger") == "manual" else "auto"
    phase = running.get("phase", "starting")
    if phase == "episodes":
        return (
            f"⏳ [{trigger}] episode extraction {running.get('processed', 0)}/{running.get('total', 0)}"
            f" → {running.get('session_id') or '-'}"
        )
    return f"⏳ [{trigger}] {_PHASE_LABELS.get(phase, phase)} phase…"


def _poll_round(client, base_totals: dict, interval: int):
    """Poll running round until completion: print phase progress and delta summary (Ctrl+C only interrupts wait, server continues)"""
    last_line = ""
    s: dict = {}
    try:
        while True:
            time.sleep(interval)
            try:
                s = client.get("/consolidate/status").json()
            except ApiError as e:
                _die(e)
            running = s.get("running")
            if not running:
                break
            line = _progress_line(running)
            if line != last_line:
                console.print(line)
                last_line = line
    except KeyboardInterrupt:
        console.print(
            "\n[yellow]Wait stopped (server continues executing); check progress with consolidate status[/yellow]"
        )
        raise typer.Exit(0)
    totals = s.get("totals") or {}
    dr = totals.get("runs", 0) - base_totals.get("runs", 0)
    de = totals.get("episodes", 0) - base_totals.get("episodes", 0)
    console.print(
        f"[green]✅ Round complete: {de} new episodes"
        f" (cumulative {totals.get('runs', 0)} rounds / {totals.get('episodes', 0)} episodes)[/green]"
    )
    if dr == 0 and de == 0:
        console.print("  No pending sessions or no new episodes this round (idempotent)")


@app.command(name="trigger")
def trigger(
    no_wait: bool = typer.Option(
        False, "--no-wait", help="Return immediately after trigger (don't wait for round completion)"
    ),
    interval: int = typer.Option(15, "--interval", help="Progress polling interval in seconds"),
    url: str = typer.Option(None, "--url"),
):
    """Async trigger a consolidation round (server runs in background; default poll progress until done, Ctrl+C only interrupts wait)"""
    client = Client(url, timeout=30.0)  # trigger only submits task, returns instantly; no long timeout needed
    try:
        base_totals = client.get("/consolidate/status").json().get("totals") or {}
        d = client.post("/consolidate/trigger").json()
    except ApiError as e:
        _die(e)
    if not d.get("started"):
        prog = d.get("progress") or {}
        console.print(
            f"[yellow]Consolidation in progress ({_progress_line(prog)}), no need to retrigger; check progress with consolidate status[/yellow]"
        )
        return
    if d.get("s3_budget_exceeded"):
        console.print(
            "[yellow]S3 budget exceeded: automatic rounds are paused, but this manual trigger is allowed "
            "and will consume the remaining quota[/yellow]"
        )
    console.print("[green]🚀 Consolidation round triggered (server executing in background)[/green]")
    if no_wait:
        console.print("Executing in background, check progress with agentstore consolidate status")
        return
    _poll_round(client, base_totals, interval)


@app.command(name="retry")
def retry(
    session: list[str] = typer.Option(None, "-s", "--session", help="Specify session IDs to retry (may repeat)"),
    force: bool = typer.Option(
        False,
        "--force/--no-force",
        help="Trigger a consolidation round immediately after reset (server runs in background, default poll progress until done)",
    ),
    no_wait: bool = typer.Option(
        False, "--no-wait", help="Return immediately after --force trigger (don't wait for round completion)"
    ),
    interval: int = typer.Option(15, "--interval", help="Progress polling interval for --force in seconds"),
    url: str = typer.Option(None, "--url"),
):
    """Retry permanently failed sessions (retry all if no -s specified)"""
    client = Client(
        url, timeout=30.0
    )  # reset/trigger both return instantly; --force uses async polling, no long timeout needed
    payload: dict = {"immediate": force}
    if session:
        payload["session_ids"] = list(session)
    try:
        base_totals = (client.get("/consolidate/status").json().get("totals") or {}) if force else {}
        d = client.post("/consolidate/retry", json=payload).json()
    except ApiError as e:
        _die(e)
    reset = d.get("reset", 0)
    not_found = d.get("not_found") or []
    if not_found:
        for sid in not_found:
            err.print(f"[yellow]⚠ Not found: {sid}[/yellow]")
    if reset == 0:
        console.print("[yellow]No permanently failed sessions to retry[/yellow]")
        return
    sids = d.get("sids") or []
    console.print(f"[green]✅ Reset {reset} sessions[/green]")
    for sid in sids:
        console.print(f"  → {sid}")
    if not force:
        console.print("Idle loop will automatically pick them up; use --force to trigger immediately")
        return
    if d.get("s3_budget_exceeded"):
        console.print(
            "[yellow]S3 budget exceeded: automatic rounds are paused, but this manual retry is allowed "
            "and will consume the remaining quota[/yellow]"
        )
    if not d.get("triggered"):
        reason = d.get("trigger_reason") or "Consolidation in progress"
        prog = d.get("progress") or {}
        line = f" ({_progress_line(prog)})" if prog else ""
        console.print(f"[yellow]⚠ {reason}{line}: reset sessions will be picked up by subsequent rounds[/yellow]")
        return
    console.print("[green]🚀 Consolidation round triggered (server executing in background)[/green]")
    if no_wait:
        console.print("Executing in background, check progress with agentstore consolidate status")
        return
    _poll_round(client, base_totals, interval)


@app.command()
def gc(
    write: bool = typer.Option(False, "--write", help="Actually write cleanup (default dry-run only reports)"),
    url: str = typer.Option(None, "--url"),
):
    """Clean up state zombie entries (superseded rules / rule_id 404 / orphan task cards)"""
    client = Client(url, timeout=120.0)  # gc probes vector store entry by entry, time grows with session count
    try:
        d = client.post("/consolidate/gc", json={"dry_run": not write}).json()
    except ApiError as e:
        _die(e)
    rules_pruned = d.get("rules_pruned") or {}
    tasks_pruned = d.get("tasks_pruned") or {}
    mode = (
        "[yellow]dry-run (use --write to commit)[/yellow]"
        if d.get("dry_run")
        else ("[green]Committed[/green]" if d.get("written") else f"[red]Not committed: {d.get('error')}[/red]")
    )
    if d.get("s3_budget_exceeded"):
        err.print("[yellow]S3 budget exceeded: automatic rounds are paused; this manual gc was allowed[/yellow]")
    console.print(f"Mode: {mode}")
    console.print(f"Rule zombies: {len(rules_pruned)} (remaining {d.get('rules_remaining')})")
    for fp, reason in list(rules_pruned.items())[:20]:
        console.print(f"  → {fp[:8]} ({reason})")
    if len(rules_pruned) > 20:
        console.print(f"  … {len(rules_pruned)} total")
    console.print(f"Task card orphans: {len(tasks_pruned)} (remaining {d.get('tasks_remaining')})")
    for sid, reason in list(tasks_pruned.items())[:10]:
        console.print(f"  → {sid} ({reason})")
