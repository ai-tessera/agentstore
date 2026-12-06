"""Knowledge document viewer (read side of import docs: list + retrieve original)"""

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


@app.command(name="list")
def list_docs(
    user_id: str = typer.Option("default", "--user", "-u"),
    url: str = typer.Option(None, "--url"),
):
    """List imported knowledge documents (source docs imported by import docs)"""
    client = Client(url)
    try:
        data = client.get("/knowledge/docs", user_id=user_id).json()
    except ApiError as e:
        _die(e)
    docs = data.get("docs", [])
    if not docs:
        console.print("[yellow]No knowledge documents yet (agentstore import docs <path> --write to import)[/yellow]")
        return
    table = make_table(title=f"Knowledge documents ({data.get('total')})")
    table.add_column("Document", overflow="fold")
    table.add_column("Chunks", justify="right", width=6)
    table.add_column("Tags", overflow="fold", width=20)
    table.add_column("Updated", width=20)
    for d in docs:
        import datetime

        ts = d.get("updated_at")
        when = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts else "-"
        table.add_row(d.get("source", ""), str(d.get("chunks", 0)), ",".join(d.get("tags") or []), when)
    console.print(table)


@app.command()
def get(
    source: str = typer.Argument(..., help="Document source (see knowledge list first column)"),
    output: Path = typer.Option(None, "--output", "-o", help="Write content to file (default print)"),
    user_id: str = typer.Option("default", "--user", "-u"),
    url: str = typer.Option(None, "--url"),
):
    """Retrieve original knowledge document text (md/txt original; pdf as extracted text)"""
    client = Client(url)
    resp = client.get("/knowledge/docs/content", source=source, user_id=user_id)
    if resp.status_code == 404:
        err.print(
            f"[red]❌ Knowledge document {source} not found (use agentstore knowledge list to view imports)[/red]"
        )
        raise typer.Exit(1)
    try:
        data = resp.json()
    except Exception:
        _die(ApiError(resp))
        return
    content = data.get("content") or ""
    if output:
        output.write_text(content, encoding="utf-8")
        console.print(f"[green]✅ Written to {output} ({len(content)} chars)[/green]")
        if data.get("encoding", "").startswith("binary"):
            console.print("[dim](PDF extracted text; download binary original from bucket by s3_path)[/dim]")
        return
    console.print_json(data={k: v for k, v in data.items() if k != "content"})
    console.print("--- Original ---")
    console.print(content)
    if data.get("truncated"):
        console.print("[yellow]⚠️ Content too long, truncated (200K char limit)[/yellow]")
