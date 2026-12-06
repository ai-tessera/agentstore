"""agentstore import docs: import knowledge documents as RAG memories

Default preview (no import), --write executes. Default verbatim slicing (zero LLM dependency),
--infer for per-chunk LLM inference. Source docs stored under knowledge/ prefix
(separate governance from generated artifacts), chunks uniformly tagged type=knowledge
for built-in hybrid recall.
Idempotent: server skips already-imported chunks by source + chunk hash, safe to re-run or update docs.
"""

import base64
from pathlib import Path

import typer
from rich.console import Console

from agentstore_cli.client import ApiError, Client, make_table

console = Console()
err = Console(stderr=True)

DEFAULT_EXTS = {".md", ".markdown", ".txt", ".text", ".pdf"}
BINARY_EXTS = {".pdf"}


def _collect_files(path: Path, glob_pattern: "str | None") -> list[Path]:
    """Collect files to import: single file directly; directory uses --glob or default extension set recursively"""
    if path.is_file():
        return [path]
    if glob_pattern:
        return sorted(p for p in path.glob(glob_pattern) if p.is_file())
    return sorted(p for p in path.rglob("*") if p.is_file() and p.suffix.lower() in DEFAULT_EXTS)


def _payload(file: Path, source: str, tag_list: list[str], infer: bool, dry_run: bool) -> dict:
    """Build import request: pdf uses base64 binary (original fidelity), md/txt uses text"""
    body: dict = {
        "source": source,
        "user_id": "default",  # server normalizes
        "infer": infer,
        "tags": tag_list,
        "dry_run": dry_run,
    }
    if file.suffix.lower() in BINARY_EXTS:
        body["content_base64"] = base64.b64encode(file.read_bytes()).decode("ascii")
    else:
        body["content"] = file.read_text(encoding="utf-8")
    return body


def run(
    path: Path = typer.Argument(..., help="Document directory or single file", exists=True),
    glob_pattern: str = typer.Option(None, "--glob", help="File filter pattern (default all md/txt/pdf)"),
    tags: str = typer.Option(None, "--tags", help="Comma-separated tags (e.g. 'gateway,ops-manual')"),
    infer: bool = typer.Option(False, "--infer", help="LLM inference mode (default verbatim slicing)"),
    write: bool = typer.Option(False, "--write", help="Actually import (default preview only)"),
    url: str = typer.Option(None, "--url"),
):
    """Import knowledge documents as RAG memories (built-in hybrid recall, source docs under knowledge/ prefix)"""
    files = _collect_files(path, glob_pattern)
    if not files:
        console.print("[yellow]No importable documents found (supports md/txt/pdf)[/yellow]")
        return
    tag_list = [t.strip() for t in (tags or "").split(",") if t.strip()]
    base = path if path.is_dir() else path.parent
    client = Client(
        url, timeout=600.0
    )  # import is batch operation: large doc embedding time grows linearly with chunk count

    def source_of(f: Path) -> str:
        return str(f.relative_to(base)) if path.is_dir() else f.name

    # 1. Preview: dry_run to get chunk plan
    plans: list[tuple[Path, dict | None, str | None]] = []  # (file, plan, error)
    for f in files:
        try:
            resp = client.post("/knowledge/docs", json=_payload(f, source_of(f), tag_list, infer, True))
            if resp.status_code >= 400:
                raise ApiError(resp)
            plans.append((f, resp.json(), None))
        except Exception as e:
            plans.append((f, None, str(e)))

    table = make_table(
        title=f"Knowledge import plan: {path} ({len(files)} docs, mode: {'infer' if infer else 'verbatim'})"
    )
    table.add_column("Document", overflow="fold")
    table.add_column("Chunks", justify="right", width=6)
    table.add_column("New", justify="right", width=6)
    table.add_column("Skipped", justify="right", width=6)
    table.add_column("Notes", overflow="fold", width=24)
    for f, plan, error in plans:
        src = source_of(f)
        if error:
            table.add_row(src, "-", "-", "-", f"[red]{error[:40]}[/red]")
        else:
            note = "Fully imported" if plan["chunks_new"] == 0 and plan["chunks_total"] > 0 else ""
            table.add_row(src, str(plan["chunks_total"]), str(plan["chunks_new"]), str(plan["chunks_skipped"]), note)
    console.print(table)

    if not write:
        if any(p and p["chunks_new"] > 0 for _, p, _ in plans):
            console.print(
                "\n[bold]Confirm then execute: [cyan]agentstore import docs "
                f"{path}{' --infer' if infer else ''} --write[/cyan][/bold]"
            )
        else:
            console.print("[green]All documents already imported (no new chunks)[/green]")
        return

    # 2. Execute import
    ok, failed = 0, []
    total_new = total_mem = 0
    for i, f in enumerate(files, 1):
        src = source_of(f)
        try:
            resp = client.post("/knowledge/docs", json=_payload(f, src, tag_list, infer, False))
            if resp.status_code >= 400:
                raise ApiError(resp)
            r = resp.json()
            ok += 1
            total_new += r["chunks_new"]
            total_mem += r["memories_created"]
            console.print(
                f"[green]{i}/{len(files)} ✅ {src} ({r['chunks_new']} new"
                f" / {r['chunks_skipped']} skipped → {r['memories_created']} memories)[/green]"
            )
        except Exception as e:
            failed.append(f"{src}: {e}")
            err.print(f"[red]{i}/{len(files)} ❌ {src}: {e}[/red]")

    console.print(
        f"\n[bold]Import complete[/bold]: success {ok}, failed {len(failed)}, new chunks {total_new}, new memories {total_mem}"
    )
    if failed:
        raise typer.Exit(1)
