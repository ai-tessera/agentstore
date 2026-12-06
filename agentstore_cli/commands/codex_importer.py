"""agentstore import codex: import Codex CLI rollout sessions to AgentStore (memory inference)

Source: ~/.codex/sessions/YYYY/MM/DD/rollout-<ts>-<uuid>.jsonl (append-only JSONL).
Each line is an envelope {"timestamp": ISO8601, "ordinal": N, "type": ..., "payload": {...}}:
- first line type="session_meta": session_id/cwd/timestamp/source/cli_version
- message items: payload has role + content[] (input_text/output_text); developer/system
  context, reasoning, function_call/-output are skipped in v1 (counted in report only).

Default preview (no import), --write executes. Idempotent: state file tracks imported sessions.
"""

import json
import re
import time
from datetime import datetime
from pathlib import Path

import typer
from rich.console import Console

from agentstore_cli.client import ApiError, Client, make_table

console = Console()
err = Console(stderr=True)
STATE_FILE = Path.home() / ".agentstore" / "import" / "import-codex.json"
DEFAULT_SESSIONS_DIR = Path.home() / ".codex" / "sessions"
KEEP_ROLES = {"user", "assistant"}

# codex delivers AGENTS.md as a user-role envelope ("# AGENTS.md instructions\n\n
# <INSTRUCTIONS>…") — static file content, not conversation; keeping it anchored
# session titles to junk (2026-11-20). Same rule as rollout._AGENTS_MD_ENVELOPE_RE.
_AGENTS_MD_ENVELOPE_RE = re.compile(r"^\s*#\s*AGENTS\.md instructions\b", re.IGNORECASE)
CHUNK = 50  # max messages per request
# Codex injects <environment_context>...</environment_context> scaffolding into user turns
# (cwd/shell/date — codex-internal, not user content); strip it so session titles and
# memory extraction see the real prompt (first user message is often ONLY this block).
_ENV_CTX_RE = re.compile(r"<environment_context>.*?</environment_context>\s*", re.DOTALL)


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_state(state: dict):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _parse_iso(ts: str | None) -> float | None:
    """ISO8601 (with Z) -> epoch seconds; None-safe"""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def _discover_rollouts(sessions_dir: Path) -> list[Path]:
    """All rollout JSONL files, newest first (filename embeds local timestamp, lexical sort works)"""
    files = sorted(sessions_dir.rglob("rollout-*.jsonl"), reverse=True)
    return files


def _parse_rollout(path: Path) -> dict | None:
    """Parse one rollout file -> {session_id, cwd, created, updated, messages, tool_calls, title_source}

    Returns None when the file has no session_meta (not a session rollout).
    Malformed lines are skipped (logged via counters), never abort the session.
    """
    meta = None
    messages: list[dict] = []
    tool_calls = 0
    first_ts: str | None = None
    last_ts: str | None = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            env = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = env.get("timestamp")
        if ts:
            if first_ts is None:
                first_ts = ts
            last_ts = ts
        payload = env.get("payload") or {}
        if env.get("type") == "session_meta":
            meta = payload
            continue
        # Message items are identified structurally (role + content list), immune to
        # envelope/payload type-string spelling across codex versions.
        role = payload.get("role")
        content = payload.get("content")
        if role and isinstance(content, list):
            if role not in KEEP_ROLES:
                continue  # developer/system context (skills/AGENTS.md/permissions) — skip
            texts = [
                c.get("text", "")
                for c in content
                if isinstance(c, dict) and c.get("type") in ("input_text", "output_text") and c.get("text")
            ]
            text = "\n".join(t for t in texts if t).strip()
            text = _ENV_CTX_RE.sub("", text).strip()
            if text:
                if role == "user" and _AGENTS_MD_ENVELOPE_RE.match(text):
                    continue  # static AGENTS.md injection, not a conversation message
                messages.append({"role": role, "content": text})
            continue
        if payload.get("type") in ("function_call", "function_call_output"):
            tool_calls += 1

    if not meta or not meta.get("session_id"):
        return None
    return {
        "session_id": meta["session_id"],
        "cwd": meta.get("cwd") or "",
        "source": meta.get("source") or "",
        "created": _parse_iso(meta.get("timestamp")) or _parse_iso(first_ts),
        "updated": _parse_iso(last_ts),
        "messages": messages,
        "tool_calls": tool_calls,
    }


def run(
    sessions_dir: str = typer.Option(
        None, "--sessions-dir", help="Codex sessions directory (default ~/.codex/sessions)"
    ),
    write: bool = typer.Option(False, "--write", help="Actually import (default preview only)"),
    force: bool = typer.Option(False, "--force", help="Re-import already imported sessions"),
    limit: int = typer.Option(None, "--limit", "-n", help="Max N sessions (newest first)"),
    delay: float = typer.Option(1.0, "--delay", help="Seconds between sessions (rate-limit LLM calls)"),
    timeout: float = typer.Option(
        600.0, "--timeout", "-t", help="Single request timeout seconds (infer goes through LLM, default 600)"
    ),
    url: str = typer.Option(None, "--url", help="AgentStore service address"),
):
    """Import Codex CLI rollout sessions (raw messages stored to bucket + LLM memory inference, idempotent)"""
    root = Path(sessions_dir).expanduser() if sessions_dir else DEFAULT_SESSIONS_DIR
    if not root.is_dir():
        err.print(f"[red]❌ Codex sessions directory not found: {root}[/red]")
        raise typer.Exit(1)

    state = _load_state()
    files = _discover_rollouts(root)
    if not files:
        console.print(f"[yellow]No rollout files under {root}[/yellow]")
        return

    todo = []
    for f in files:
        # filename: rollout-<ts>-<uuid>.jsonl -> uuid is the session id
        sid = f.stem.rsplit("-", 5)[-5:]  # uuid has 5 dash-separated parts
        sid = "-".join(sid) if len(sid) == 5 else f.stem
        # Identity = filename uuid (unique per rollout file). meta.session_id carries the
        # PARENT thread id for subagent sessions — do not use it as identity (collision).
        if not force and sid in state:
            continue
        todo.append((sid, f))
    if limit:
        todo = todo[:limit]

    table = make_table(
        title=(
            f"Import plan: {root} ({len(files)} rollout files total, {len(todo)} pending import, "
            f"{len(files) - len(todo)} already imported and skipped)"
        )
    )
    table.add_column("#", width=4)
    table.add_column("Session ID", overflow="fold")
    table.add_column("File", overflow="fold")
    for i, (sid, f) in enumerate(todo[:20], 1):
        table.add_row(str(i), sid, f.name[:44])
    if len(todo) > 20:
        table.add_row("...", f"{len(todo) - 20} more", "")
    console.print(table)

    if not todo:
        console.print("[green]✅ all sessions already imported (--force to re-import)[/green]")
        return
    if not write:
        console.print(
            f"\n[bold]{len(todo)} sessions pending import. Confirm: [cyan]agentstore import codex --write[/cyan][/bold]"
        )
        return

    client = Client(url, timeout=timeout)  # infer goes through LLM, timeout set by --timeout
    imported, skipped, failed = 0, 0, []
    for i, (sid, f) in enumerate(todo, 1):
        try:
            parsed = _parse_rollout(f)
            if not parsed:
                skipped += 1
                console.print(f"[dim]{i}/{len(todo)} {sid} no session_meta, skipping[/dim]")
                continue
            messages = parsed["messages"]
            if not messages:
                skipped += 1
                console.print(
                    f"[dim]{i}/{len(todo)} {sid} no text messages "
                    f"({parsed['tool_calls']} tool calls only), skipping[/dim]"
                )
                continue
            # Source real timestamps from rollout lines (import time must not be used as session time)
            session_times = {}
            if parsed["created"]:
                session_times["session_created_at"] = parsed["created"]
            if parsed["updated"]:
                session_times["session_updated_at"] = parsed["updated"]
            # Chunked write (preserve original session_id, refs traceable); metadata.source anchors agent
            total_created = 0
            for off in range(0, len(messages), CHUNK):
                chunk = messages[off : off + CHUNK]
                resp = client.post(
                    f"/sessions/{sid}/messages",
                    json={
                        "user_id": "default",  # server normalizes
                        "messages": chunk,
                        "infer": True,
                        "metadata": {"source": "codex", "directory": parsed["cwd"]},
                        **session_times,
                    },
                )
                if resp.status_code >= 400:
                    raise ApiError(resp)
                total_created += resp.json().get("memories_created", 0)
            state[sid] = {
                "imported_at": time.time(),
                "messages": len(messages),
                "memories": total_created,
                "cwd": parsed["cwd"],
            }
            imported += 1
            console.print(
                f"[green]{i}/{len(todo)} ✅ {sid} ({len(messages)} msgs → {total_created} memories) "
                f"{parsed['cwd']}[/green]"
            )
            _save_state(state)
            if i < len(todo):
                time.sleep(delay)
        except Exception as e:
            failed.append(f"{sid}: {e}")
            err.print(f"[red]{i}/{len(todo)} ❌ {sid}: {e}[/red]")

    _save_state(state)
    console.print(f"import complete: success {imported}, skipped {skipped}, failed {len(failed)}")
    if failed:
        raise typer.Exit(1)
