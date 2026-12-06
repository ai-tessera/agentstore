"""Vector backend migration commands (p7): migrate vectors / verify / reembed / clear

Flow (v4 lock+tombstone two-phase):
  1. agentstore migrate vectors --to mobilecloud --bucket my-vectors (dry-run preview)
  2. Add --write to execute: migration lock → grace → identity hard check → transfer → coarse verify → tombstone
  3. agentstore migrate verify --to mobilecloud ... (independent read-only verify, exit code 0/1)
  4. Update config.yaml vector_store section per output and restart service

Source/target capability matrix: lancedb_s3, mobilecloud can be source or target; s3_vectors,
aliyun_oss_vectors can only be target (mem0 built-in S3Vectors lacks list_with_vectors
full read interface). lancedb_s3 target uses --s3-uri for location (credentials inherit storage.s3);
vector bucket targets use --bucket (credentials from exports VECTOR_*).
"""

import asyncio
import json
import os

import typer
from rich.console import Console

from agentstore.llm_client import AgentStoreConfig
from agentstore.migrate_service import MigrateService
from agentstore.storage.factory import get_file_storage

app = typer.Typer(no_args_is_help=True)
console = Console()


def _load():
    path = os.environ.get("AGENTSTORE_CONFIG", "config.yaml")
    config = AgentStoreConfig(path)
    storage = get_file_storage(**config.get_storage_config())
    return config, storage


def _target_cfg(provider, bucket, index, endpoint, region, dims, metric, s3_uri=None, config=None) -> dict:
    """CLI params → target backend config

    Vector bucket backends (mobilecloud/s3_vectors/aliyun_oss_vectors): credentials from exports
    env vars VECTOR_ACCESS_KEY/SECRET_KEY.
    lancedb_s3: use --s3-uri for target location; endpoint/credentials default inherit current
    storage.s3 config (same storage plane as source), overrideable via --endpoint/--region.
    """
    if provider == "lancedb_s3":
        cfg = {
            "s3_uri": s3_uri,
            "collection_name": index,
            "embedding_model_dims": dims,
            "distance_metric": metric,
        }
        s3 = config.storage.get("s3", {}) if config else {}
        cfg["endpoint_url"] = endpoint or s3.get("endpoint_url")
        cfg["region_name"] = region or s3.get("region")
        cfg["access_key"] = s3.get("access_key")
        cfg["secret_key"] = s3.get("secret_key")
        return {k: v for k, v in cfg.items() if v is not None}

    cfg = {
        "vector_bucket_name": bucket,
        "collection_name": index,
        "embedding_model_dims": dims,
        "distance_metric": metric,
    }
    if endpoint:
        cfg["endpoint_url"] = endpoint
    if region:
        cfg["region_name"] = region
    ak = os.environ.get("VECTOR_ACCESS_KEY")
    sk = os.environ.get("VECTOR_SECRET_KEY")
    if ak and sk:
        cfg["access_key"] = ak
        cfg["secret_key"] = sk
    if provider == "s3_vectors":  # AWS uses IAM default chain, no explicit AK/SK needed
        cfg.pop("access_key", None)
        cfg.pop("secret_key", None)
    return {k: v for k, v in cfg.items() if v is not None}


def _print_verify(report: dict):
    for c in report["checks"]:
        mark = "[green]✅[/green]" if c["passed"] else "[red]❌[/red]"
        console.print(f"  {mark} {c['check']}: {c['detail']}")
    console.print(
        f"[bold]Verification {'passed' if report['passed'] else 'failed'}[/bold]"
        f" ({report['level']}, source {report['source_count']} / target {report['target_count']})"
    )


@app.command(name="vectors")
def migrate_vectors(
    to: str = typer.Option(..., "--to", help="Target backend (lancedb_s3/mobilecloud/s3_vectors/aliyun_oss_vectors)"),
    bucket: str = typer.Option(
        None, "--bucket", help="Target vector bucket name (required for vector bucket backends)"
    ),
    s3_uri: str = typer.Option(
        None, "--s3-uri", help="Target S3 location (required for lancedb_s3, e.g. s3://bucket/prefix/)"
    ),
    index: str = typer.Option("mem0", "--index", help="Target index name"),
    endpoint: str = typer.Option(None, "--endpoint", help="Target endpoint (lancedb_s3 defaults to storage.s3)"),
    region: str = typer.Option(None, "--region", help="Target region"),
    dims: int = typer.Option(None, "--dims", help="Vector dimensions (default follows source config)"),
    metric: str = typer.Option("cosine", "--metric", help="Distance metric"),
    grace: int = typer.Option(60, "--grace", help="Migration lock grace seconds (visibility window for all sides)"),
    write: bool = typer.Option(False, "--write", help="Actually execute (default dry-run preview)"),
):
    """Migrate vectors to new backend (default dry-run preview; --write to execute transfer)

    Source/target constraints: source must be the provider configured in current config.yaml,
    and must support full read (lancedb_s3/mobilecloud can be source; s3_vectors/aliyun_oss_vectors
    can only be target). During migration, write path is rejected by gatekeeper; after completion
    old config writes are rejected (tombstone), update config.yaml vector_store section and restart.
    """
    config, storage = _load()
    svc = MigrateService(config, storage)
    cur = config.vector_store
    cur_provider = cur.get("provider", "lancedb_s3")
    # Dimensions default follows source config; if unset, infer from embedder model (same logic as build_mem0_config)
    from agentstore.llm_client import _detect_embedding_dims

    cur_dims = cur.get(cur_provider, {}).get("embedding_model_dims") or _detect_embedding_dims(
        config.embedder.get("config", {})
    )
    to_cfg = _target_cfg(to, bucket, index, endpoint, region, dims or cur_dims, metric, s3_uri=s3_uri, config=config)
    if to == "lancedb_s3":
        if not to_cfg.get("s3_uri"):
            console.print("[red]--s3-uri required (lancedb_s3 target location, e.g. s3://bucket/prefix/)[/red]")
            raise typer.Exit(1)
    elif not to_cfg.get("vector_bucket_name"):
        console.print("[red]--bucket required (target vector bucket name)[/red]")
        raise typer.Exit(1)

    result = asyncio.run(svc.migrate(to, to_cfg, grace_seconds=grace, write=write))
    if result.get("dry_run"):
        console.print("[bold]Migration plan (dry-run preview)[/bold]")
        console.print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        console.print(
            "\n[yellow]Confirm then add --write to execute. Credentials read from VECTOR_* env vars in exports.[/yellow]"
        )
        return
    _print_verify(result["verify"])
    if result["verify"]["passed"]:
        console.print(
            "\n[green]✅ Transfer complete, tombstone set.[/green] Update config.yaml "
            f"vector_store section to provider: {to} with the above target params, then restart service."
        )
    else:
        console.print(
            "\n[red]⚠️ Verification not fully passed — tombstone recorded verify failure, use migrate verify --level full to investigate then decide.[/red]"
        )


@app.command(name="reembed")
def migrate_reembed(
    write: bool = typer.Option(False, "--write", help="Actually execute (default dry-run preview)"),
    force: bool = typer.Option(False, "--force", help="Force re-run even if _meta already matches current model"),
):
    """In-place re-embed all vectors after switching embedder model (preserves id/metadata; stop service first)

    Usage: edit config.yaml embedder.model → agentstore stop → migrate reembed --write → start service.
    Old and new model dimensions must be identical (lancedb table schema is fixed); different dimensions require rebuild
    from scratch.
    """
    # Liveness check: reject if service is running (running service holds old embedder, concurrent writes unsafe)
    from agentstore_cli.client import ApiError, Client

    try:
        Client(None, timeout=2.0).get("/health")
        alive = True
    except ApiError:
        alive = False
    if alive:
        console.print(
            "[red]Service is still running — please stop first before re-embedding: agentstore stop (or systemctl --user stop agentstore)[/red]"
        )
        raise typer.Exit(1)

    config, storage = _load()
    svc = MigrateService(config, storage)

    def _progress(done: int, total: int):
        console.print(f"\rRe-embed progress {done}/{total}", end="")

    result = asyncio.run(svc.reembed(write=write, force=force, progress=_progress))
    if result.get("skipped"):
        console.print(
            f"[green]No re-embed needed[/green]: _meta already current model ({result['to_model']}). --force to overwrite."
        )
        return
    if result.get("dry_run"):
        console.print("[bold]Re-embed plan (dry-run preview)[/bold]")
        console.print(json.dumps(result, ensure_ascii=False, indent=2))
        console.print(
            "\n[yellow]Confirm then add --write to execute. First use of new model requires online weight download.[/yellow]"
        )
        return
    console.print(
        f"\n[green]✅ Re-embed complete[/green]: {result['updated']} entries"
        f" ({result['from_model']} → {result['to_model']}), _meta.json identity updated, service can be started."
    )


@app.command(name="verify")
def migrate_verify(
    to: str = typer.Option(..., "--to", help="Target backend (lancedb_s3/mobilecloud/s3_vectors/aliyun_oss_vectors)"),
    bucket: str = typer.Option(
        None, "--bucket", help="Target vector bucket name (required for vector bucket backends)"
    ),
    s3_uri: str = typer.Option(None, "--s3-uri", help="Target S3 location (required for lancedb_s3)"),
    index: str = typer.Option("mem0", "--index"),
    endpoint: str = typer.Option(None, "--endpoint", help="Target endpoint (lancedb_s3 defaults to storage.s3)"),
    region: str = typer.Option(None, "--region"),
    dims: int = typer.Option(None, "--dims"),
    metric: str = typer.Option("cosine", "--metric"),
    level: str = typer.Option("coarse", "--level", help="coarse (count+sample) / full (exhaustive equality)"),
    sample: int = typer.Option(5, "--sample", help="Sample count for coarse level"),
):
    """Independent read-only verification of migration result (repeatable; exit code 0=pass 1=fail)"""
    config, storage = _load()
    svc = MigrateService(config, storage)
    cur = config.vector_store
    cur_provider = cur.get("provider", "lancedb_s3")
    from agentstore.llm_client import _detect_embedding_dims

    cur_dims = cur.get(cur_provider, {}).get("embedding_model_dims") or _detect_embedding_dims(
        config.embedder.get("config", {})
    )
    to_cfg = _target_cfg(to, bucket, index, endpoint, region, dims or cur_dims, metric, s3_uri=s3_uri, config=config)
    report = asyncio.run(svc.verify(to_provider=to, to_cfg=to_cfg, level=level, sample=sample))
    _print_verify(report)
    raise typer.Exit(0 if report["passed"] else 1)


@app.command(name="clear")
def migrate_clear(
    lock: bool = typer.Option(False, "--lock", help="Clear migration lock (crash residue)"),
    tombstone: bool = typer.Option(
        False, "--tombstone", help="Clear tombstone (same-location rebuild/rollback scenario)"
    ),
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation"),
):
    """Clear migration markers (lock/tombstone) — ops recovery command

    Scenarios: migration process crash left stale lock causing continuous write rejection;
    or confirmed rollback/rebuild, need to lift tombstone write rejection of old config.
    Before clearing, confirm no migration in progress — wrongly clearing lock can cause
    two concurrent migrations to corrupt target; wrongly clearing tombstone lets old
    config continue writing abandoned backend.
    """
    from agentstore.migrate_service import LOCK_PATH, TOMBSTONE_PATH

    if not lock and not tombstone:
        console.print("[yellow]Specify --lock and/or --tombstone[/yellow]")
        raise typer.Exit(1)
    if not yes:
        targets = [x for x, flag in ((LOCK_PATH, lock), (TOMBSTONE_PATH, tombstone)) if flag]
        typer.confirm(f"Confirm deletion of migration markers {targets}?", abort=True)

    config, storage = _load()

    async def _clear():
        removed = []
        for path, flag in ((LOCK_PATH, lock), (TOMBSTONE_PATH, tombstone)):
            if not flag:
                continue
            # file_exists pre-check: LocalFileStorage.remove silently skips missing files, won't raise FileNotFoundError
            if not await storage.file_exists(path):
                console.print(f"[dim]{path} not found (no need to clear)[/dim]")
                continue
            await storage.remove(path)
            removed.append(path)
        return removed

    removed = asyncio.run(_clear())
    for path in removed:
        console.print(f"[green]Cleared {path}[/green]")
