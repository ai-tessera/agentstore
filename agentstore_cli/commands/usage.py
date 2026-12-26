"""Token usage & budget visibility: agentstore usage (F14)"""

import typer
from rich.console import Console

from agentstore_cli.client import ApiError, Client, make_table

console = Console()
err = Console(stderr=True)


def _die(e: ApiError):
    err.print(f"[red]❌ {e}[/red]")
    raise typer.Exit(1)


def _fmt(n: int) -> str:
    return f"{n:,}"


def _fmt_bytes(n: int) -> str:
    if n >= 1099511627776:
        return f"{n / 1099511627776:.1f} TB"
    if n >= 1073741824:
        return f"{n / 1073741824:.1f} GB"
    if n >= 1048576:
        return f"{n / 1048576:.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def run(
    days: int = typer.Option(7, "--days", "-d", help="Days of history to show (max 31)"),
    url: str = typer.Option(None, "--url"),
    show_s3: bool = typer.Option(False, "--s3", help="Show S3 operation metrics"),
):
    """View token usage & budget status (today by scope + daily history)"""
    client = Client(url)
    try:
        resp = client.get("/usage", days=days)
        if resp.status_code == 404:
            err.print(
                "[red]❌ /usage not found on the server — the running service predates this feature; "
                "restart it to load the new code (agentstore restart / systemctl --user restart agentstore)[/red]"
            )
            raise typer.Exit(1)
        if resp.status_code >= 400:
            _die(ApiError(resp))
        d = resp.json()
    except ApiError as e:
        _die(e)

    totals = d.get("totals") or {}
    limit = d.get("limit", 0)
    exceeded = d.get("exceeded", False)
    console.print(f"[bold]Token usage[/bold] ({d.get('today', '?')} UTC, all devices)")
    console.print(
        f"  Today: {_fmt(totals.get('total', 0))} tokens"
        f" (prompt {_fmt(totals.get('prompt', 0))} / completion {_fmt(totals.get('completion', 0))})"
    )
    if limit:
        pct = min(100, totals.get("total", 0) * 100 // limit)
        flag = " [red]EXCEEDED — new LLM calls blocked until UTC midnight[/red]" if exceeded else ""
        console.print(f"  Budget: {_fmt(limit)}/day ({pct}%){flag}")
    else:
        console.print("  Budget: unlimited (set budget.daily_token_limit in config.yaml to cap)")

    rate = d.get("llm_rate_limit") or {}
    rate_global = rate.get("llm_calls_per_minute") or {}
    rate_session = rate.get("llm_calls_per_session_per_minute") or {}
    if rate_global.get("limit") or rate_session.get("limit"):
        global_limit = rate_global.get("limit", 0)
        session_limit = rate_session.get("limit", 0)
        global_txt = (
            f"{_fmt(rate_global.get('used', 0))}/{_fmt(global_limit)} calls/min" if global_limit else "unlimited"
        )
        session_txt = f"{_fmt(session_limit)}/session/min" if session_limit else "unlimited/session"
        console.print(f"  LLM rate: {global_txt}, {session_txt} (sliding 60s)")

    s3_budget = d.get("s3_budget") or {}
    if s3_budget:
        limits = s3_budget.get("limits") or {}
        today = s3_budget.get("today") or {}
        ops = today.get("ops", 0)
        nbytes = today.get("bytes", 0)
        ops_limit = limits.get("ops", 0)
        bytes_limit = limits.get("bytes", 0)
        ops_txt = f"{_fmt(ops)}/{_fmt(ops_limit)}" if ops_limit else f"{_fmt(ops)}/unlimited"
        bytes_txt = (
            f"{_fmt_bytes(nbytes)}/{_fmt_bytes(bytes_limit)}" if bytes_limit else f"{_fmt_bytes(nbytes)}/unlimited"
        )
        flag = ""
        if s3_budget.get("exceeded"):
            dims = ", ".join(s3_budget.get("exceeded_dimensions") or [])
            flag = (
                f" [red]EXCEEDED ({dims}) - automatic backup/consolidation paused; "
                "manual operations still allowed until UTC midnight[/red]"
            )
        console.print(f"  S3 budget: {ops_txt} ops, {bytes_txt} per UTC day{flag}")

    by_scope = d.get("by_scope") or {}
    if by_scope:
        t = make_table("Scope", "Prompt", "Completion", "Total")
        for scope, c in sorted(by_scope.items(), key=lambda kv: kv[1].get("total", 0), reverse=True):
            t.add_row(scope, _fmt(c.get("prompt", 0)), _fmt(c.get("completion", 0)), _fmt(c.get("total", 0)))
        console.print(t)

    history = d.get("days") or []
    if len(history) > 1:
        t = make_table("Date", "Prompt", "Completion", "Total")
        for h in history:
            t.add_row(
                h.get("date", "?"),
                _fmt(h.get("prompt", 0)),
                _fmt(h.get("completion", 0)),
                _fmt(h.get("total", 0)),
            )
        console.print(t)

    if show_s3:
        s3_data = d.get("s3")
        if not s3_data:
            console.print("\n[dim]S3 metrics not available (s3_metrics not enabled on server)[/dim]")
        else:
            console.print(f"\n[bold]S3 operations[/bold] ({d.get('today', '?')} UTC, all devices)")
            total_ops = s3_data.get("total_ops", 0)
            total_bytes = s3_data.get("total_bytes", 0)
            console.print(f"  Today: {_fmt(total_ops)} ops, {_fmt_bytes(total_bytes)}")
            by_op = s3_data.get("by_op", {})
            if by_op:
                t2 = make_table("Op", "Count", "Data", "Share")
                for op in ["get", "put", "del", "list", "head", "copy"]:
                    c = by_op.get(op)
                    if not c or c.get("count", 0) == 0:
                        continue
                    pct = (c.get("bytes", 0) / total_bytes * 100) if total_bytes else 0
                    t2.add_row(op, _fmt(c.get("count", 0)), _fmt_bytes(c.get("bytes", 0)), f"{pct:.1f}%")
                console.print(t2)
            by_scope = s3_data.get("by_scope", {})
            if by_scope:
                t3 = make_table("Scope", "Ops", "Data", "Top ops")
                for scope in ["vectors", "memory", "sync", "consolidation", "usage", "artifacts"]:
                    c = by_scope.get(scope)
                    if not c or c.get("count", 0) == 0:
                        continue
                    ops_items = sorted(
                        c.get("ops", {}).items(),
                        key=lambda kv: kv[1].get("count", 0),
                        reverse=True,
                    )[:3]
                    top = [f"{op}({v.get('count', 0)})" for op, v in ops_items]
                    t3.add_row(scope, _fmt(c.get("count", 0)), _fmt_bytes(c.get("bytes", 0)), ", ".join(top))
                console.print(t3)
            s3_days = d.get("s3_days") or []
            if len(s3_days) > 1:
                # Daily history: one row per UTC date, one column per op with
                # "count / bytes" cells. All op columns are always shown (zeros
                # included) so day-over-day comparison reads column-wise.
                t4 = make_table()
                t4.add_column("Date", no_wrap=True)
                for col in ("Total ops", "Total data", "get", "put", "del", "list", "head", "copy"):
                    t4.add_column(col)
                for h in s3_days:
                    by_op = h.get("by_op") or {}
                    cells = [
                        f"{_fmt((by_op.get(op) or {}).get('count', 0))} / "
                        f"{_fmt_bytes((by_op.get(op) or {}).get('bytes', 0))}"
                        for op in ["get", "put", "del", "list", "head", "copy"]
                    ]
                    t4.add_row(
                        h.get("date", "?"),
                        _fmt(h.get("total_ops", 0)),
                        _fmt_bytes(h.get("total_bytes", 0)),
                        *cells,
                    )
                console.print(t4)
            console.print(
                "\n[dim]LanceDB vector I/O is tracked via native lancedb metrics (scope: vectors)."
                " File storage tracked via boto3 instrumentation.[/dim]"
            )
