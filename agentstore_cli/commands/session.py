"""Session operations"""

import re
from datetime import datetime

import typer
from rich.console import Console
from rich.markup import escape

from agentstore_cli.client import ApiError, Client, make_table

# Legacy auto sessions (bare mem add produces these; current versions use manual-adds-{date}-{device} daily aggregation):
# session-{second-level timestamp} or session-{second-level timestamp}-{uuid8}
_AUTO_SESSION_RE = re.compile(r"^session-\d{9,}(-[0-9a-f]{8})?$")

# OpenCode native session ID: ses_ + base62 encoding (no underscore in middle, ~20-30 chars),
# e.g. ses_e5927a55cffeVhENVfsb3khjef, ses_f18bd637fffeQAMUahI0mjSi92
_OPENCODE_SESSION_RE = re.compile(r"^ses_[0-9a-zA-Z]{20,}$")

# Codex native session ID: UUID (8-4-4-4-12 hex with dashes),
# e.g. 01a1f431-8996-77a3-9ca9-95cdac1bbb52 (codex rollout sessions)
_CODEX_SESSION_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

# Plugin memory capture wrapper session (opencode-mem0.ts generateSessionId): ses_{unixts}_{hex6}
# Note: distinguish from native IDs — native has no underscore in middle, wrapper is ses_{10-digit}_{6-digit-hex}
_PLUGIN_SESSION_RE = re.compile(r"^ses_\d{9,}_[0-9a-f]{6}$")

app = typer.Typer(no_args_is_help=True)
console = Console()
err = Console(stderr=True)


def _fmt_ts(ts) -> str:
    """epoch seconds → local time YYYY-MM-DD HH:MM; missing shows placeholder"""
    if ts is None:
        return "[dim]-[/dim]"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "[dim]-[/dim]"


# Role prefixes: distinguish prompts (user, > prefix) from LLM responses (assistant, indent), etc.
_ROLE_PREFIX = {
    "user": ("> ", "cyan bold"),
    "assistant": ("  ", "white"),
    "system": ("$ ", "dim italic"),
    "tool": ("# ", "dim"),
}


def _render_msg(role: str, content: str, truncate: int) -> str:
    """Render single message: [role]+prefix+content; truncate>0 truncates and notes original length.

    Message content is markup-escaped: chat text routinely contains bracket
    fragments like [/pdf] or [x, which Rich parses as markup -- a stray closing
    tag raises MarkupError and cuts off the whole session listing (2026-12-12
    finding). Escape AFTER truncating so the limit counts user-perceived
    characters and never splits a \\[ escape pair. The role label and the
    truncation note keep their intentional markup (the note's own opening
    bracket is \\[-escaped -- unescaped it was silently parsed as a fake tag
    and the [total N chars] length info vanished).
    """
    prefix, style = _ROLE_PREFIX.get(role, ("? ", "yellow"))
    full = str(content)
    label = f"[{style}]\\[{role}][/{style}]"  # \[ escaped: prevent Rich from swallowing [user] etc. as markup
    if truncate > 0 and len(full) > truncate:
        return f"{label} {prefix}{escape(full[:truncate])} [dim]...\\[total {len(full)} chars][/dim]"
    return f"{label} {prefix}{escape(full)}"


def _die(e: ApiError):
    err.print(f"[red]❌ {e}[/red]")
    raise typer.Exit(1)


@app.command(name="list")
def list_sessions(
    user_id: str = typer.Option("default", "--user", "-u"),
    show_all: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="Include auto wrapper sessions and internal sessions (plugin captures, manual-adds aggregation, rebuilds, etc.)",
    ),
    url: str = typer.Option(None, "--url"),
):
    """List agent native sessions (default: opencode/zl ses_* and codex UUID ids; --all includes wrapper/internal sessions)"""
    client = Client(url)
    try:
        # The server fans out per-session storage reads; with remote object storage
        # this can exceed the 30s client default, so allow extra headroom.
        data = client.get("/sessions", user_id=user_id, timeout=120.0).json()
    except ApiError as e:
        _die(e)
    sessions = data.get("sessions", [])
    hidden_auto = 0
    hidden_internal = 0
    if not show_all:
        kept = []
        for s in sessions:
            sid = s.get("session_id", "")
            if _AUTO_SESSION_RE.match(sid):
                hidden_auto += 1
            elif not (_OPENCODE_SESSION_RE.match(sid) or _CODEX_SESSION_RE.match(sid)):
                hidden_internal += 1
            else:
                kept.append(s)
        sessions = kept
    if not sessions:
        msg = "[yellow]No sessions[/yellow]"
        if hidden_auto:
            msg += f" ({hidden_auto} auto sessions hidden"
            if hidden_internal:
                msg += f", {hidden_internal} internal sessions"
            msg += ", --all to show)"
        elif hidden_internal:
            msg += f" ({hidden_internal} internal sessions hidden, --all to show)"
        console.print(msg)
        return
    title = f"Sessions ({len(sessions)})"
    parts = []
    if hidden_auto:
        parts.append(f"{hidden_auto} auto sessions")
    if hidden_internal:
        parts.append(f"{hidden_internal} internal sessions")
    if parts:
        title += f" ({' / '.join(parts)} hidden, --all to show)"
    table = make_table(title=title)
    table.add_column("Session ID", overflow="fold")
    table.add_column("Name", overflow="fold")
    table.add_column("Agent", no_wrap=True)
    table.add_column("Created", no_wrap=True)
    table.add_column("Updated", no_wrap=True)
    for s in sessions:
        title = s.get("title") or ""
        display = title[:60] + "..." if len(title) > 60 else title
        if not display:
            display = "[dim](untitled)[/dim]"
        table.add_row(
            s.get("session_id", ""),
            display,
            s.get("agent") or "[dim]-[/dim]",
            _fmt_ts(s.get("created_at")),
            _fmt_ts(s.get("updated_at")),
        )
    console.print(table)


@app.command()
def show(
    session_id: str = typer.Argument(..., help="Session ID"),
    user_id: str = typer.Option("default", "--user", "-u"),
    truncate: int = typer.Option(0, "--truncate", "-t", help="Message truncation chars, 0=no truncation"),
    url: str = typer.Option(None, "--url"),
):
    """View full session messages"""
    client = Client(url)
    try:
        data = client.get(f"/sessions/{session_id}", user_id=user_id).json()
    except ApiError as e:
        _die(e)
    messages = data.get("messages", [])
    if not messages:
        console.print(f"[yellow]Session {session_id} has no messages[/yellow]")
        return
    console.print(f"[bold]Session {session_id} ({len(messages)} messages)[/bold]")
    for m in messages:
        console.print(_render_msg(m.get("role", "?"), m.get("content", ""), truncate))


@app.command()
def delete(
    session_id: str = typer.Argument(..., help="Session ID"),
    user_id: str = typer.Option("default", "--user", "-u"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    url: str = typer.Option(None, "--url"),
):
    """Delete session and cascade-delete associated content (memories/objects/cursors, irreversible)"""
    client = Client(url)
    if not yes:
        typer.confirm(
            f"Confirm deletion of session {session_id} and all associated content (memories/raw objects/cursors, irreversible)?",
            abort=True,
        )
    try:
        data = client.delete(f"/sessions/{session_id}", user_id=user_id).json()
    except ApiError as e:
        _die(e)
    console.print(
        f"[green]✅ Session {session_id} deleted[/green]: "
        f"memories {data.get('deleted_memories', 0)}, "
        f"objects {data.get('deleted_objects', 0)}, "
        f"cursors {len(data.get('cursors_purged', []))}"
    )


@app.command()
def replay(
    session_id: str = typer.Argument(..., help="Session ID"),
    user_id: str = typer.Option("default", "--user", "-u"),
    truncate: int = typer.Option(0, "--truncate", "-t", help="Message truncation chars, 0=no truncation"),
    url: str = typer.Option(None, "--url"),
):
    """Episode timeline replay (consolidated: five-tuple narrative; not consolidated: fallback message timeline with hint)"""
    client = Client(url)
    try:
        data = client.get(f"/sessions/{session_id}/episodes", user_id=user_id).json()
    except ApiError as e:
        _die(e)
    episodes = data.get("episodes", [])
    if episodes:
        console.print(f"[bold]Session {session_id} episode timeline ({len(episodes)} episodes)[/bold]")
        for i, ep in enumerate(episodes, 1):
            console.print(f"\n[cyan]#{i} {ep.get('goal', '')}[/cyan]")
            console.print(f"   Result: {ep.get('outcome', '')}")
            if ep.get("lesson"):
                console.print(f"   [green]Lesson: {ep['lesson']}[/green]")
            scene = ep.get("scene") or ""
            console.print(f"   [dim]({scene})[/dim]")
        return
    # Not consolidated: fallback to message timeline
    console.print(
        f"[yellow]Session {session_id} not yet consolidated (run agentstore consolidate trigger) — showing message timeline below[/yellow]"
    )
    try:
        data = client.get(f"/sessions/{session_id}", user_id=user_id).json()
    except ApiError as e:
        _die(e)
    messages = data.get("messages", [])
    if not messages:
        console.print(f"[yellow]Session {session_id} has no messages[/yellow]")
        return
    for m in messages:
        console.print(_render_msg(m.get("role", "?"), m.get("content", ""), truncate))
