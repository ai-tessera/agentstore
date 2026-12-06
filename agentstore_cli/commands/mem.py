"""Memory operations"""

from datetime import datetime

import typer
from rich.console import Console

from agentstore_cli.client import ApiError, Client, make_table


def _fmt_iso_local(iso: str) -> str:
    """ISO8601 (server stores UTC) → local time MM-DD HH:MM; fallback to raw slice on parse failure"""
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        return iso[:16].replace("T", " ")[5:]


app = typer.Typer(no_args_is_help=True)
console = Console()
err = Console(stderr=True)


def _die(e: ApiError):
    err.print(f"[red]❌ {e}[/red]")
    raise typer.Exit(1)


@app.command()
def add(
    text: str = typer.Argument(..., help="Content to remember"),
    user_id: str = typer.Option("default", "--user", "-u", help="user_id (server normalizes)"),
    verbatim: bool = typer.Option(False, "--verbatim", help="Store verbatim (no inference)"),
    tags: str = typer.Option(None, "--tags", "-t", help="Manual tags (comma-separated, union with auto-tagging)"),
    session: str = typer.Option(
        None,
        "--session",
        "-s",
        help="Assign to specified session (default manual-adds-{date}-{device} daily aggregation)",
    ),
    url: str = typer.Option(None, "--url"),
):
    """Write memory (default LLM inference, --verbatim for raw storage)"""
    client = Client(url, timeout=600.0)  # mem add goes through LLM inference, 30s default would always timeout
    body: dict = {
        "messages": [{"role": "user", "content": text}],
        "user_id": user_id,
        "infer": not verbatim,
    }
    if session:
        body["session_id"] = session
    if tags:
        body["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
    try:
        resp = client.post("/v3/memories/add/", json=body)
        if resp.status_code >= 400:
            # Server errors unified as readable text (ApiError has json/text fallback, no more raw JSONDecodeError)
            _die(ApiError(resp))
        data = resp.json()
    except ApiError as e:
        _die(e)
    n = data.get("memories_created", 0)
    dup = data.get("duplicates_removed", 0)
    if n:
        ids = [r.get("id") for r in data.get("results", []) if r.get("id")]
        if ids:
            console.print(
                f"[green]✅ Stored {n} memories[/green] (id: {ids[0]}"
                + (f" and {len(ids) - 1} more" if len(ids) > 1 else "")
                + f", session: {data.get('session_id')})"
            )
        else:
            console.print(f"[green]✅ Stored {n} memories[/green] (session: {data.get('session_id')})")
        if dup:
            console.print(f"[dim]Duplicate removal: cleaned {dup} duplicates[/dim]")
    else:
        console.print("[yellow]⚠️ No new memories added (may duplicate existing ones)[/yellow]")


@app.command()
def search(
    query: str = typer.Argument(..., help="Search query"),
    top_k: int = typer.Option(5, "--top-k", "-k", help="Number of results"),
    user_id: str = typer.Option("default", "--user", "-u"),
    url: str = typer.Option(None, "--url"),
):
    """Semantic memory search"""
    client = Client(url, timeout=600.0)  # mem search also requires LLM embedding
    try:
        data = client.post(
            "/v3/memories/search/",
            json={
                "query": query,
                "user_id": user_id,
                "top_k": top_k,
            },
        ).json()
    except ApiError as e:
        _die(e)
    results = data.get("results", [])
    if not results:
        console.print("[yellow]No matching memories found[/yellow]")
        return
    table = make_table(title=f"Search '{query}' ({data.get('total')} results)")
    table.add_column("Score", justify="right", width=8)
    table.add_column("Memory", overflow="fold")
    for r in results:
        score = f"{r['score']:.3f}" if r.get("score") is not None else "-"
        table.add_row(score, r.get("memory", ""))
    console.print(table)


@app.command(name="list")
def list_memories(
    user_id: str = typer.Option("default", "--user", "-u"),
    page: int = typer.Option(None, "--page", "-p", help="Page number (starts at 1, requires --size)"),
    size: int = typer.Option(
        None, "--size", "-s", help="Page size (default all; pass to enable server-side pagination)"
    ),
    url: str = typer.Option(None, "--url"),
):
    """List memories (default all; --size enables pagination)"""
    client = Client(url, timeout=600.0)  # mem list also requires service access
    body: dict = {"user_id": user_id}
    if size:
        body["page_size"] = size
        body["page"] = page or 1
    try:
        data = client.post("/v3/memories/", json=body).json()
    except ApiError as e:
        _die(e)
    results = data.get("results", [])
    if not results:
        console.print("[yellow]No memories[/yellow]")
        return
    # Type/tag columns: type is system single-value; tags are multi-dimensional (manual + auto-tagging)
    table = make_table(title=f"All memories ({data.get('count')})")
    table.add_column("ID", no_wrap=True)  # Full UUID, no wrapping, copyable (for get/delete)
    table.add_column("Created", no_wrap=True)  # Ascending created_at on full path; store-native order with --size
    table.add_column("Type", no_wrap=True)
    table.add_column("Tags", overflow="fold", max_width=24)
    table.add_column("Memory", overflow="fold")
    for r in results:
        meta = r.get("metadata") or {}
        created = _fmt_iso_local(r.get("created_at") or "")
        tag_str = ",".join(meta.get("tags") or [])
        table.add_row(r.get("id", ""), created, meta.get("type") or "-", tag_str, r.get("memory", ""))
    console.print(table)
    if size:
        console.print(
            f"[dim]Page {data.get('page')} / page size {data.get('page_size')} / total {data.get('count')}"
            f" (--page {int(data.get('page') or 1) + 1} --size {data.get('page_size')} for next page)[/dim]"
        )


@app.command()
def tag(
    memory_id: str = typer.Argument(..., help="Memory ID"),
    add: str = typer.Option("", "--add", "-a", help="Tags to add (comma-separated)"),
    remove: str = typer.Option("", "--remove", "-r", help="Tags to remove (comma-separated)"),
    url: str = typer.Option(None, "--url"),
):
    """Manually maintain memory tags (--add/--remove comma-separated; union with auto-tagging)"""
    client = Client(url)
    resp = client.get(f"/v1/memories/{memory_id}/")
    if resp.status_code == 404:
        err.print(f"[red]❌ Memory {memory_id} not found[/red]")
        raise typer.Exit(1)
    meta = resp.json().get("metadata") or {}
    current = set(meta.get("tags") or [])
    add_set = {t.strip() for t in add.split(",") if t.strip()}
    remove_set = {t.strip() for t in remove.split(",") if t.strip()}
    if not add_set and not remove_set:
        console.print(f"Current tags: {sorted(current) or '(none)'}")
        return
    new_tags = sorted((current | add_set) - remove_set)
    resp = client.put(f"/v1/memories/{memory_id}/", json={"metadata": {**meta, "tags": new_tags}})
    if resp.status_code >= 400:
        _die(ApiError(resp))
    console.print(f"[green]✅ Tags updated[/green]: {new_tags or '(cleared)'}")


@app.command()
def get(memory_id: str = typer.Argument(...), url: str = typer.Option(None, "--url")):
    """Get single memory detail"""
    client = Client(url, timeout=600.0)  # mem get accesses service
    resp = client.get(f"/v1/memories/{memory_id}/")
    if resp.status_code == 404:
        err.print(f"[red]❌ Memory {memory_id} not found[/red]")
        raise typer.Exit(1)
    console.print_json(data=resp.json())


@app.command()
def delete(memory_id: str = typer.Argument(...), url: str = typer.Option(None, "--url")):
    """Delete single memory"""
    client = Client(url, timeout=600.0)  # mem delete accesses service
    resp = client.delete(f"/v1/memories/{memory_id}/")
    if resp.status_code == 404:
        err.print(f"[red]❌ Memory {memory_id} not found[/red]")
        raise typer.Exit(1)
    console.print(f"[green]✅ Deleted {memory_id}[/green]")


@app.command()
def clear(
    user_id: str = typer.Option("default", "--user", "-u"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    url: str = typer.Option(None, "--url"),
):
    """Clear all user memories (dangerous operation)"""
    if not yes:
        typer.confirm(f"Confirm clearing all memories for {user_id}?", abort=True)
    client = Client(url, timeout=600.0)  # mem clear accesses service
    try:
        data = client.delete("/v1/memories/", user_id=user_id).json()
    except ApiError as e:
        _die(e)
    console.print(f"[green]✅ Cleared (deleted {data.get('deleted', 0)})[/green]")
