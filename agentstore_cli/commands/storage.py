"""Storage maintenance commands (currently: LanceDB vector old-version cleanup)."""

import os

import typer
from rich.console import Console

from agentstore.llm_client import AgentStoreConfig
from agentstore.vector_maintenance import VectorCleanupError, VectorCleanupService

app = typer.Typer(no_args_is_help=True)
console = Console()
err = Console(stderr=True)


def _fmt_bytes(n: int) -> str:
    n = int(n or 0)
    if n >= 1024**4:
        return f"{n / 1024**4:.2f} TiB"
    if n >= 1024**3:
        return f"{n / 1024**3:.2f} GiB"
    if n >= 1024**2:
        return f"{n / 1024**2:.2f} MiB"
    if n >= 1024:
        return f"{n / 1024:.2f} KiB"
    return f"{n} B"


def _config_path(config: str | None) -> str:
    path = config or os.environ.get("AGENTSTORE_CONFIG") or "~/.agentstore/config.yaml"
    return os.path.expanduser(path)


def _load_service(config: str | None) -> VectorCleanupService:
    return VectorCleanupService(AgentStoreConfig(_config_path(config)))


def _service_running() -> bool:
    from agentstore_cli.client import ApiError, Client

    try:
        Client(None, timeout=2.0).get("/health")
        return True
    except ApiError:
        return False


def _print_risk():
    console.print("[yellow]\u26a0\ufe0f  Execution risk warning:[/yellow]")
    console.print(
        "  \u2022 Runs LanceDB optimize(cleanup_older_than=0, delete_unverified=True): removes ALL old "
        "versions except the latest and deletes unverified/in-progress transaction files."
    )
    console.print(
        "  \u2022 Any service, process, or other device still reading/writing an older version can fail; "
        "older versions cannot be rolled back."
    )
    console.print(
        "  \u2022 Requires stopping AgentStore service and confirming no other device/writer uses this bucket."
    )
    console.print(
        "  \u2022 Writes a new compacted snapshot/index (small S3 PUT/GET cost) and deletes obsolete objects."
    )


def _print_preview(info: dict):
    console.print("[bold]LanceDB vector cleanup \u2014 preview only (no changes made)[/bold]")
    console.print(f"Table: {info['table_uri']}")
    console.print(
        f"Current active table: {info['rows']} rows, {info['fragments']} fragments, "
        f"{_fmt_bytes(info['active_data_bytes'])} data, {info['indices']} index(es)"
    )
    console.print(f"S3 objects under table: {info['s3_objects']} objects, {_fmt_bytes(info['s3_bytes'])}")
    breakdown = info.get("s3_breakdown") or {}
    if breakdown:
        parts = [
            f"{name}: {entry.get('objects', 0)} objs / {_fmt_bytes(entry.get('bytes', 0))}"
            for name, entry in sorted(breakdown.items(), key=lambda kv: -kv[1].get("bytes", 0))
            if entry.get("bytes", 0) or entry.get("objects", 0)
        ]
        if parts:
            console.print("  Breakdown: " + "; ".join(parts))
    console.print(
        f"Estimated reclaimable: [bold]~{_fmt_bytes(info['estimated_reclaim_bytes'])}[/bold] "
        "(total S3 bytes minus current active data bytes; new index/snapshot overhead not modeled)"
    )
    console.print()
    _print_risk()
    console.print(
        "\n[yellow]Preview only. After stopping all writers, re-run with --force to execute:[/yellow] "
        "agentstore storage cleanup --force"
    )


@app.command("cleanup")
def cleanup(
    target: str = typer.Option(
        "vectors",
        "--target",
        help="Cleanup target (currently supported: vectors; future targets can be added here)",
    ),
    force: bool = typer.Option(False, "--force", help="Actually execute cleanup (default: preview estimate only)"),
    config: str = typer.Option(
        None, "--config", help="config.yaml path (default: ~/.agentstore/config.yaml or AGENTSTORE_CONFIG)"
    ),
):
    """Preview or execute storage cleanup (currently LanceDB vector old versions; lancedb_s3 only)."""
    try:
        if target != "vectors":
            raise VectorCleanupError(f"unsupported cleanup target {target!r} (supported: vectors)")
        svc = _load_service(config)
        if not force:
            _print_preview(svc.preview())
            return
        _print_risk()
        if _service_running():
            err.print(
                "\n[red]\u274c AgentStore service is still running \u2014 stop it first "
                "(agentstore stop / systemctl --user stop agentstore), and ensure no other device or "
                "process is writing to this bucket.[/red]"
            )
            raise typer.Exit(1)
        result = svc.cleanup()
        console.print(
            f"\n[green]\u2705 Cleanup complete[/green]: reclaimed "
            f"{_fmt_bytes(result['reclaimed_bytes'])} ({result['reclaimed_objects']} objects); "
            f"table now {result['rows_after']} rows / {result['fragments_after']} fragments"
        )
        console.print(
            f"  Before: {result['before']['objects']} objects / {_fmt_bytes(result['before']['bytes'])}; "
            f"After: {result['after']['objects']} objects / {_fmt_bytes(result['after']['bytes'])}"
        )
    except (FileNotFoundError, VectorCleanupError, ValueError) as exc:
        err.print(f"[red]\u274c Vector cleanup failed:[/red] {exc}")
        raise typer.Exit(1) from exc
