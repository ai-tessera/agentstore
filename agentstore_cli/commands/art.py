"""Artifact operations"""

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


TEXT_EXTS = {
    "md",
    "markdown",
    "txt",
    "text",
    "json",
    "yaml",
    "yml",
    "py",
    "ts",
    "js",
    "java",
    "go",
    "rs",
    "c",
    "cpp",
    "h",
    "sh",
    "html",
    "htm",
    "css",
    "xml",
    "csv",
    "log",
    "svg",
}


@app.command()
def save(
    file: Path = typer.Argument(..., help="File to save", exists=True, readable=True),
    type: str = typer.Option(None, "--type", "-t", help="Artifact type (default: extension)"),
    session: str = typer.Option("cli", "--session", "-s", help="Session ID"),
    desc: str = typer.Option(None, "--desc", "-d", help="Description"),
    user_id: str = typer.Option("default", "--user", "-u"),
    url: str = typer.Option(None, "--url"),
):
    """Save file as artifact (multipart direct upload, no base64 bloat)"""
    ext = file.suffix.lstrip(".").lower()
    art_type = type or ext or "text"
    size = file.stat().st_size
    client = Client(url)
    try:
        data = client.upload(
            "/artifacts/upload",
            file_path=str(file),
            fields={
                "type": art_type,
                "session_id": session,
                "user_id": user_id,
                "description": desc or str(file),
            },
        ).json()
    except ApiError as e:
        _die(e)
    console.print(f"[green]✅ Artifact saved: {data.get('artifact_id')} ({size}B)[/green]")
    console.print(f"   {data.get('s3_path')}")


@app.command()
def get(
    artifact_id: str = typer.Argument(..., help="Artifact ID (art-xxxxxxxx)"),
    output: Path = typer.Option(None, "--output", "-o", help="Write content to file (default: print)"),
    url: str = typer.Option(None, "--url"),
):
    """Read artifact by ID"""
    client = Client(url)
    # Get metadata first (JSON endpoint)
    resp = client.get(f"/artifacts/{artifact_id}/")
    if resp.status_code == 404:
        err.print(f"[red]❌ Artifact {artifact_id} not found[/red]")
        raise typer.Exit(1)
    meta = resp.json()
    art_ext = meta.get("type", "bin")
    is_text = art_ext in TEXT_EXTS

    if output:
        # Use /content endpoint to download raw bytes (preserves binary integrity)
        content_resp = client.get(f"/artifacts/{artifact_id}/content")
        output.write_bytes(content_resp.content)
        console.print(f"[green]✅ Written to {output} ({output.stat().st_size}B)[/green]")
    else:
        for k, v in meta.items():
            if k not in ("content", "content_base64"):
                console.print(f"[bold]{k}:[/bold] {v}")
        if is_text:
            content_resp = client.get(f"/artifacts/{artifact_id}/content")
            try:
                text = content_resp.text
                console.print("--- Content ---")
                console.print(text)
            except Exception:
                console.print("[dim](Content cannot be decoded as text)[/dim]")
        else:
            console.print(f"[dim](Binary artifact, {meta.get('size_bytes', '?')}B, use -o to download)[/dim]")


@app.command(name="list")
def list_artifacts(
    session: str = typer.Option(None, "--session", "-s", help="Filter by session"),
    user_id: str = typer.Option("default", "--user", "-u"),
    url: str = typer.Option(None, "--url"),
):
    """List artifacts"""
    client = Client(url)
    params = {"user_id": user_id}
    if session:
        params["session_id"] = session
    try:
        data = client.get("/artifacts", **params).json()
    except ApiError as e:
        _die(e)
    items = data.get("artifacts", [])
    if not items:
        console.print("[yellow]No artifacts[/yellow]")
        return
    table = make_table(title=f"Artifacts ({data.get('total')})")
    table.add_column("ID", width=14)
    table.add_column("Type", width=8)
    table.add_column("Session", overflow="fold")
    for a in items:
        table.add_row(a.get("artifact_id", ""), a.get("type", ""), a.get("session_id") or "")
    console.print(table)


@app.command()
def delete(
    artifact_id: str = typer.Argument(..., help="Artifact ID (art-xxxxxxxx)"),
    url: str = typer.Option(None, "--url"),
):
    """Delete artifact (not cascaded by session deletion)"""
    client = Client(url)
    try:
        resp = client.delete(f"/artifacts/{artifact_id}")
        data = resp.json()
    except ApiError as e:
        _die(e)
    console.print(f"[green]✅ Artifact deleted: {data.get('artifact_id')}[/green]")
