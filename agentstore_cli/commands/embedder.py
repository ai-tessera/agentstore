"""Embedder helpers: optional fastembed model prefetch for local ONNX embeddings."""

from __future__ import annotations

import json
import os
from pathlib import Path

import typer
import yaml
from rich.console import Console

from agentstore import fastembed_bootstrap as fb

app = typer.Typer(no_args_is_help=True)
console = Console()
err = Console(stderr=True)


def _config_path() -> Path:
    return Path(os.environ.get("AGENTSTORE_CONFIG", "~/.agentstore/config.yaml")).expanduser()


def _load_config(config: Path) -> dict:
    if not config.exists():
        raise FileNotFoundError(f"Config file not found: {config}")
    cfg = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    if not isinstance(cfg, dict):
        raise ValueError(f"Config root must be a mapping: {config}")
    return cfg


def embedder_settings(config: Path) -> dict:
    """Return provider/model/cache/endpoint for the configured embedder."""
    cfg = _load_config(config)
    embedder = cfg.get("embedder") or {}
    env = cfg.get("env") or {}
    provider = embedder.get("provider") or "ollama"
    embedder_config = embedder.get("config") or {}
    return {
        "provider": provider,
        "model": embedder_config.get("model"),
        "cache_dir": env.get("FASTEMBED_CACHE_PATH") or fb.default_cache_dir(),
        "endpoint": env.get("HF_ENDPOINT"),
    }


def status_for_config(config: Path, cache_dir: str | None = None) -> dict:
    """Return cache status; non-fastembed providers are reported as not required."""
    settings = embedder_settings(config)
    if settings["provider"] != "fastembed":
        return {
            "provider": settings["provider"],
            "required": False,
            "complete": True,
            "cache_dir": cache_dir or settings["cache_dir"],
            "model": settings["model"],
            "status": "not-required",
        }
    return {
        "provider": "fastembed",
        "required": True,
        **fb.model_cache_status(settings["model"], cache_dir or settings["cache_dir"]),
    }


def prefetch_for_config(
    config: Path,
    cache_dir: str | None = None,
    *,
    source: str = "auto",
    endpoint: str | None = None,
    offline: bool = False,
) -> dict:
    """Prefetch the configured fastembed model; no-op for custom embedder services."""
    settings = embedder_settings(config)
    if settings["provider"] != "fastembed":
        return {
            "provider": settings["provider"],
            "required": False,
            "status": "not-required",
            "cache_dir": cache_dir or settings["cache_dir"],
            "model": settings["model"],
        }
    return {
        "provider": "fastembed",
        "required": True,
        **fb.prefetch_model(
            settings["model"],
            cache_dir or settings["cache_dir"],
            source=source,
            endpoint=endpoint or settings["endpoint"],
            offline=offline,
        ),
    }


def _print_status(result: dict) -> None:
    if not result.get("required", True):
        console.print(
            f"[green]Embedder provider is {result.get('provider')!r}; fastembed weights are not required.[/green]"
        )
        return
    if result.get("complete"):
        console.print(f"[green]fastembed model ready:[/green] {result.get('model')}")
        console.print(f"Cache: {result.get('cache_dir')}")
        if result.get("snapshot"):
            console.print(f"Snapshot: {result.get('snapshot')}")
    else:
        console.print(f"[yellow]fastembed model is not cached:[/yellow] {result.get('model')}")
        console.print(f"Cache: {result.get('cache_dir')}")
        console.print("Run: agentstore embedder prefetch")


@app.command("prefetch")
def prefetch(
    cache_dir: str = typer.Option(None, "--cache-dir", help="fastembed cache directory (overrides config env)"),
    source: str = typer.Option("auto", "--source", help="Download source: auto | hf | modelscope"),
    endpoint: str = typer.Option(None, "--endpoint", help="HuggingFace endpoint/mirror (sets HF_ENDPOINT)"),
    offline: bool = typer.Option(False, "--offline", help="Check the cache only; never use the network"),
    check: bool = typer.Option(False, "--check", help="Check whether the model is cached and exit"),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON"),
):
    """Prefetch fastembed model weights, or skip when a custom embedder is configured."""
    config = _config_path()
    try:
        if check or offline:
            result = status_for_config(config, cache_dir)
            if not result.get("complete"):
                if json_output:
                    typer.echo(json.dumps(result))
                else:
                    _print_status(result)
                raise typer.Exit(1)
        else:
            result = prefetch_for_config(
                config,
                cache_dir,
                source=source,
                endpoint=endpoint,
                offline=offline,
            )
    except (FileNotFoundError, ValueError, RuntimeError, yaml.YAMLError) as exc:
        if json_output:
            typer.echo(json.dumps({"status": "error", "error": str(exc)}))
        else:
            err.print(f"[red]Fastembed prefetch failed:[/red] {exc}")
        raise typer.Exit(1) from exc

    if json_output:
        typer.echo(json.dumps(result))
    else:
        _print_status(result)
