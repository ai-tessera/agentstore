"""agentstore CLI tool: AgentStore service management & memory/artifact/session/backup operations"""

import json
import os
from pathlib import Path

import typer

from agentstore_cli import daemon
from agentstore_cli.commands import (
    art,
    codex_importer,
    consolidate,
    docs_importer,
    doctor,
    embedder,
    importer,
    kmem,
    knowledge,
    mem,
    migrate,
    plugin,
    service,
    session,
    setup,
    storage,
    uninstall,
    usage,
)
from agentstore_cli.commands import backup as backup_commands

app = typer.Typer(
    name="agentstore",
    help="AgentStore CLI: start service + memory/artifact/session/backup management (replace curl)",
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _version_flag(value: bool):
    """-v/--version: print version and exit immediately (eager, no subcommand needed)"""
    if value:
        from agentstore_cli import __version__

        typer.echo(f"agentstore {__version__}")
        raise typer.Exit()


@app.callback()
def _app_callback(
    version: bool = typer.Option(
        False,
        "--version",
        "-v",
        help="Show version and exit",
        callback=_version_flag,
        is_eager=True,
    ),
):
    """AgentStore CLI"""


app.add_typer(mem.app, name="mem", help="Memory operations (add/search/list/get/delete/clear)")
app.add_typer(embedder.app, name="embedder", help="Embedder model management (prefetch/check)")
app.add_typer(art.app, name="art", help="Artifact operations (save/get/list/update/delete)")
app.add_typer(knowledge.app, name="knowledge", help="Knowledge docs (list/get, read side of import docs)")
app.add_typer(consolidate.app, name="consolidate", help="Consolidation (status/trigger, p6)")
app.add_typer(migrate.app, name="migrate", help="Vector backend migration (vectors/verify, p7)")
app.add_typer(storage.app, name="storage", help="Storage maintenance (cleanup old vector versions/orphans)")
app.add_typer(session.app, name="session", help="Session operations (list/show)")
app.add_typer(service.app, name="service", help="systemd auto-start management (install/uninstall)")
app.add_typer(kmem.app, name="kmem", help="zl native memory (kmem) disable/enable/status")
app.add_typer(plugin.app, name="plugin", help="Plugin lifecycle (list/install/uninstall)")
app.add_typer(backup_commands.app, name="__backup_internal", hidden=True)
app.command(name="doctor", help="Environment health check (exports/Ollama/S3/opencode serve)")(doctor.run)
app.command(name="usage", help="Token usage & budget status (today by scope + history)")(usage.run)
app.command(name="setup", help="Setup wizard (preview default/--write execute, auto-backup old config)")(setup.run)
app.command(name="uninstall", help="Uninstall (preview default/--write execute; keep credentials & bucket data)")(
    uninstall.run
)


@app.command(name="version")
def version_cmd():
    """Show CLI and service version"""
    from agentstore_cli import __version__

    typer.echo(f"agentstore CLI {__version__}")
    port = daemon.default_port()
    try:
        import httpx

        resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=2.0)
        typer.echo(f"Service running (port {port}), version {resp.json().get('version', '?')}")
    except Exception:
        typer.echo("Service not running (check version after agentstore start)")


# import subcommand group: opencode / zl (history sessions) / docs (knowledge docs)
import_app = typer.Typer(no_args_is_help=True)
import_app.command(name="opencode", help="Import OpenCode history sessions (memory inference, idempotent)")(
    importer.run
)


def _import_zl(
    directory: str = typer.Option(None, "--directory", "-d", help="zl project directory"),
    all_projects: bool = typer.Option(
        False, "--all-projects", help="Auto-discover all projects for batch import (GET /project)"
    ),
    write: bool = typer.Option(False, "--write", help="Actually import (default preview only)"),
    force: bool = typer.Option(False, "--force", help="Re-import already imported sessions"),
    limit: int = typer.Option(None, "--limit", "-n", help="Max N sessions per directory (newest first)"),
    delay: float = typer.Option(1.0, "--delay", help="Seconds between sessions (rate-limit LLM calls)"),
    opencode_url: str = typer.Option(
        None, "--opencode-url", help="agent serve address (default: 127.0.0.1:4097 for zl)"
    ),
    timeout: float = typer.Option(
        600.0, "--timeout", "-t", help="Single request timeout seconds (infer goes through LLM, default 600)"
    ),
    url: str = typer.Option(None, "--url", help="AgentStore service address"),
):
    """Import zl history sessions (same REST API as opencode, different serve port)

    NOTE: keep the option set in sync with `import opencode` (importer.run's signature).
    A lambda/**kwargs wrapper here previously swallowed all options — typer introspects
    real function signatures only.
    """
    importer.run(
        directory=directory,
        all_projects=all_projects,
        write=write,
        force=force,
        limit=limit,
        delay=delay,
        agent="zl",
        opencode_url=opencode_url,
        timeout=timeout,
        url=url,
    )


import_app.command(name="zl", help="Import zl history sessions (same REST API as opencode, different serve port)")(
    _import_zl
)
import_app.command(name="codex", help="Import Codex CLI rollout sessions (~/.codex/sessions JSONL, memory inference)")(
    codex_importer.run
)
import_app.command(name="docs", help="Import knowledge docs (RAG memory, default verbatim slicing)")(docs_importer.run)
app.add_typer(import_app, name="import", help="Import history data/knowledge docs (opencode / zl / codex / docs)")


@app.command()
def start(
    exports: str = typer.Option(None, "--exports", "-e", help="exports credential file path (default ./exports)"),
    config: str = typer.Option(None, "--config", "-c", help="config.yaml path (default in project)"),
    port: int = typer.Option(daemon.default_port(), "--port", "-p", help="Service port (default: last used port)"),
):
    """Start AgentStore service (background daemon)"""
    try:
        pid = daemon.start(exports=exports, config=config, port=port)
    except RuntimeError as e:
        typer.secho(f"❌ {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    typer.secho(f"✅ AgentStore started (pid={pid}): http://127.0.0.1:{port}", fg=typer.colors.GREEN)
    typer.echo(f"   Log: {daemon.log_file()}")


@app.command()
def stop():
    """Stop AgentStore service (systemd managed: guide to systemctl; orphan process: port fallback)"""
    pid = daemon.stop(port=daemon.default_port())
    if pid:
        typer.secho(f"✅ Stopped (pid={pid})", fg=typer.colors.GREEN)
    else:
        typer.echo("Service not running (or already guided)")


@app.command()
def restart(
    exports: str = typer.Option(None, "--exports", "-e"),
    config: str = typer.Option(None, "--config", "-c"),
    port: int = typer.Option(daemon.default_port(), "--port", "-p"),
):
    """Restart AgentStore service"""
    daemon.stop()
    try:
        pid = daemon.start(exports=exports, config=config, port=port)
    except RuntimeError as e:
        typer.secho(f"❌ {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    typer.secho(f"✅ Restarted (pid={pid}): http://127.0.0.1:{port}", fg=typer.colors.GREEN)


@app.command()
def status(port: int = typer.Option(daemon.default_port(), "--port", "-p")):
    """View service status"""
    st = daemon.status(port)
    if st["running"] and st["healthy"] and st.get("managed_by") == "other":
        typer.secho(
            (
                f"✅ Port {port} healthy (non-daemon managed — systemd or external startup; "
                f"for systemd use systemctl --user status agentstore)"
            ),
            fg=typer.colors.GREEN,
        )
    elif st["running"] and st["healthy"]:
        typer.secho(f"✅ Running (pid={st['pid']}), health check passed", fg=typer.colors.GREEN)
    elif st["running"]:
        typer.secho(f"⚠️  Process exists (pid={st['pid']}) but health check not passed", fg=typer.colors.YELLOW)
    else:
        typer.echo("❌ Not running")
    typer.echo(f"   Log: {st['log']}")


@app.command()
def logs(
    lines: int = typer.Option(50, "--lines", "-n", help="Output last N lines"),
    follow: bool = typer.Option(False, "--follow", "-f", help="Follow continuously"),
):
    """View service logs"""
    try:
        daemon.tail_logs(lines, follow)
    except FileNotFoundError as e:
        typer.secho(f"❌ {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)


@app.command()
def serve():
    """Run AgentStore service in foreground (launched by start as daemon; also for direct debugging)"""
    import uvicorn

    # Credential chain injection: systemd/bare/docker paths have no daemon pre-injection, serve is self-contained
    # (setdefault is idempotent — shell env takes priority, config.yaml env section injected separately by
    # AgentStoreConfig)
    for k, v in daemon.load_exports(None).items():
        os.environ.setdefault(k, v)
    port = int(os.environ.get("AGENTSTORE_PORT") or daemon.read_port() or daemon.DEFAULT_PORT)
    # Write port file + self-heal MCP URL — aligned with daemon.start() behavior,
    # ensures plugin reads correct port when serve is run directly (otherwise port drift causes ECONNREFUSED)
    daemon._port_file().parent.mkdir(exist_ok=True)
    daemon._port_file().write_text(str(port))
    daemon._heal_mcp_url(port)
    uvicorn.run("api_server:app", host="127.0.0.1", port=port, log_level="info")


@app.command()
def restore(
    session_id: str = typer.Argument(None, help="Session ID to restore (omit with --all)"),
    all_sessions: bool = typer.Option(
        False, "--all", help="Batch restore all backed-up sessions belonging to current project"
    ),
    url: str = typer.Option(None, "--url", "-u", help="AgentStore service address"),
    workdir: str = typer.Option(".", "--workdir", "-w", help="opencode import working directory (project directory)"),
):
    """Cross-device session restore: download backup from AgentStore and import to local agent

    Match by projectID (git remote origin → root commit hash) across platforms.
    Auto-rewrite directory to local path. Skip if local has more messages (protect newer data).
    Auto-detects opencode/zl CLI based on backup metadata.
    """

    import shutil

    from agentstore.sync_service import resolve_agent_cli
    from agentstore_cli.client import ApiError, Client

    # codex restores are pure file placement server-side and need no local CLI; if the
    # session turns out to need opencode/zl the server 503s with the precise reason
    if not resolve_agent_cli() and not shutil.which("codex"):
        typer.secho("❌ No agent CLI (opencode/zl/codex) found in PATH", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    client = Client(url)

    if all_sessions:
        try:
            result = client.post(
                "/sessions/restore",
                {
                    "all": True,
                    "workdir": str(Path(workdir).resolve()),
                },
            ).json()
        except ApiError as e:
            typer.secho(f"❌ {e}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        typer.secho(
            f"✅ Batch restore completed: imported {result.get('imported', 0)} sessions to current project",
            fg=typer.colors.GREEN,
        )
        if result.get("skipped_local_newer"):
            typer.echo(f"   Skipped {result['skipped_local_newer']} locally newer sessions (message count protection)")
        if result.get("skipped_other_project"):
            typer.echo(f"   Skipped {result['skipped_other_project']} sessions from other projects")
        if result.get("no_backup"):
            typer.echo(f"   {result['no_backup']} sessions have no full-fidelity backup (recall-only)")
        if result.get("no_cli"):
            typer.echo(f"   {result['no_cli']} sessions skipped (no opencode/zl CLI for import)")
        return

    if not session_id:
        typer.secho(
            "❌ Specify session ID, or use --all for batch restore of current project sessions",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)

    try:
        result = client.post(
            "/sessions/restore",
            {
                "session_id": session_id,
                "workdir": str(Path(workdir).resolve()),
            },
        ).json()
    except ApiError as e:
        typer.secho(f"❌ {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    if result.get("status") == "skipped":
        typer.echo(f"⏭️  Skipped {session_id[-8:]}: local has more messages than backup, protected from overwrite")
        return
    src_agent = result.get("source_agent") or "opencode"
    resume_hint = (
        f"codex resume {session_id}" if src_agent == "codex" else f'{src_agent} run --session {session_id} "continue"'
    )
    typer.secho(
        f"✅ Session restored ({result.get('messages', 0)} messages), run: {resume_hint}",
        fg=typer.colors.GREEN,
    )


@app.command()
def backup(
    url: str = typer.Option(None, "--url", "-u", help="AgentStore service address"),
):
    """Backup current project sessions to S3"""
    from agentstore_cli.client import Client
    from agentstore_cli.commands.backup import _backup_trigger

    _backup_trigger(client=Client(url))


def _synthesize_export(session_id: str, messages: list, workdir: str) -> dict:
    """recall flat messages → degraded export.json acceptable by opencode import

    Tested with opencode 1.19.4 import (required fields: info slug/projectID/directory/agent/model,
    message-level modelID/providerID, assistant parentID/path/tokens, etc.; missing throws Missing key).
    """
    import hashlib
    import time

    now_ms = int(time.time() * 1000)
    wd = str(Path(workdir).resolve())
    pid = hashlib.sha1(wd.encode()).hexdigest()
    t0 = now_ms - len(messages) * 1000
    out = []
    prev_user_mid = None
    for i, m in enumerate(messages):
        mid = f"msg-{session_id}-{i:04d}"
        created = t0 + i * 1000
        if m.get("role") == "assistant":
            info = {
                "id": mid,
                "sessionID": session_id,
                "role": "assistant",
                "time": {"created": created},
                "agent": "build",
                "mode": "build",
                "parentID": prev_user_mid or f"msg-{session_id}-0000",
                "providerID": "unknown",
                "modelID": "unknown",
                "path": {"cwd": wd, "root": wd},
                "cost": 0,
                "finish": "stop",
                "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            }
        else:
            prev_user_mid = mid
            info = {
                "id": mid,
                "sessionID": session_id,
                "role": "user",
                "time": {"created": created},
                "agent": "build",
                "model": {"providerID": "unknown", "modelID": "unknown"},
                "summary": {"diffs": []},
            }
        out.append(
            {
                "info": info,
                "parts": [
                    {
                        "id": f"prt-{session_id}-{i:04d}",
                        "sessionID": session_id,
                        "messageID": mid,
                        "type": "text",
                        "text": m.get("content", ""),
                    }
                ],
            }
        )
    return {
        "info": {
            "id": session_id,
            "slug": f"restored-{session_id[-6:]}",
            "projectID": pid,
            "directory": wd,
            "path": "",
            "title": f"[Degraded recovery] {session_id}",
            "agent": "build",
            "model": {"id": "unknown", "providerID": "unknown"},
            "version": "1.19.4",
            "time": {"created": t0, "updated": now_ms},
        },
        "messages": out,
    }


def _do_import(client, session_id: str, data: dict, workdir: str):
    """Write downloaded export.json to temp file and run agent CLI import"""
    import subprocess
    import tempfile

    src_agent = (data.get("info") or {}).get("source_agent")
    from agentstore.sync_service import resolve_agent_cli

    cli = resolve_agent_cli(src_agent)
    if not cli:
        typer.secho("❌ No agent CLI (opencode/zl) available for import", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(data, f, ensure_ascii=False)
        tmp = f.name
    typer.echo(f"Preparing to import {session_id} ({len(data.get('messages', []))} messages) → {tmp} (using {cli})")

    try:
        result = subprocess.run([cli, "import", tmp], cwd=workdir, capture_output=True, text=True)
        out = (result.stdout + result.stderr).strip()
        typer.echo(out)
        if result.returncode != 0:
            typer.secho(f"❌ {cli} import failed (exit={result.returncode})", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        typer.secho(f'✅ Session restored, run: {cli} run --session {session_id} "continue"', fg=typer.colors.GREEN)
    finally:
        # pland #33: always remove the temp export — delete=False without unlink leaks it
        os.unlink(tmp)


if __name__ == "__main__":
    app()
