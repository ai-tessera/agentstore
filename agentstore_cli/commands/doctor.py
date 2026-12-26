"""doctor environment health check command"""

import os
from pathlib import Path

import httpx
import typer
from rich.console import Console

from agentstore_cli import daemon
from agentstore_cli.client import make_table

console = Console()


def _check(name: str, ok: bool, detail: str = "", warn: bool = False) -> dict:
    return {"name": name, "ok": ok, "detail": detail, "warn": warn}


def _fastembed_cache_check(embedder_config: dict) -> dict:
    """Report whether the configured fastembed model snapshot is complete (no network)."""
    try:
        from agentstore.fastembed_bootstrap import model_cache_status

        cache = model_cache_status(embedder_config.get("model"), os.environ.get("FASTEMBED_CACHE_PATH"))
        if cache["complete"]:
            return _check("fastembed model cache", True, cache["snapshot"] or cache["cache_dir"])
        return _check(
            "fastembed model cache",
            False,
            f"not cached ({cache['cache_dir']}) \u2014 run: agentstore embedder prefetch",
        )
    except Exception as e:
        return _check("fastembed model cache", False, f"check failed: {e}")


_EXPORT_KEYS = [
    "VECTOR_ACCESS_KEY",
    "VECTOR_SECRET_KEY",
    "S3_ENDPOINT",
    "VECTOR_REGION",
    "AIGATEWAY_BASE_URL",
    "AIGATEWAY_API_KEY",
]


def _load_exports_with_fallback() -> dict:
    """Credential loading: shell env vars first, fallback to ~/.agentstore/exports file if missing"""
    from agentstore_cli import daemon

    env = {k: os.environ.get(k) for k in _EXPORT_KEYS}
    file_env = daemon.load_exports(None)
    for k in env:
        if not env[k] and file_env.get(k):
            env[k] = file_env[k]
    return env


def _resolve(val, env: dict) -> str:
    """Config value resolution: literal first; ${VAR} placeholder resolved from env; otherwise (None/non-string) returns empty"""
    if not isinstance(val, str) or not val:
        return ""
    if val.startswith("${") and val.endswith("}"):
        return env.get(val[2:-1], "")
    return val


def _s3_settings(cfg_path: str, env: dict) -> dict:
    """S3 check params — same source as service: config.yaml storage.s3 literals first, ${VAR} fallback to exports/env

    Fix: old version hardcoded bucket name agentstore-demo + endpoint/AK from exports only (decoupled from actual service
    config chain).
    """
    import yaml

    s3 = {}
    try:
        if os.path.exists(cfg_path):
            s3 = (yaml.safe_load(open(cfg_path)) or {}).get("storage", {}).get("s3", {}) or {}
    except Exception:
        s3 = {}
    backend = ""
    try:
        if os.path.exists(cfg_path):
            backend = (yaml.safe_load(open(cfg_path)) or {}).get("storage", {}).get("backend", "s3") or "s3"
    except Exception:
        backend = "s3"
    return {
        "backend": backend,
        "bucket": _resolve(s3.get("bucket"), env),
        "endpoint": _resolve(s3.get("endpoint_url"), env) or env.get("S3_ENDPOINT", ""),
        "ak": _resolve(s3.get("access_key"), env) or env.get("VECTOR_ACCESS_KEY", ""),
        "sk": _resolve(s3.get("secret_key"), env) or env.get("VECTOR_SECRET_KEY", ""),
        "region": _resolve(s3.get("region"), env) or env.get("VECTOR_REGION") or "us-east-1",
    }


def _llm_settings(llm_cfg: dict, env: dict) -> dict:
    """LLM check params — same source as service: config.yaml llm.config literals first, ${VAR} fallback to exports/env

    Fix: old version took the bearer key only from env AIGATEWAY_API_KEY, so a portable install whose key
    lives solely in config.yaml reported a false 401 on the LLM endpoint check.
    """
    return {
        "base": (_resolve(llm_cfg.get("openai_base_url"), env) or env.get("AIGATEWAY_BASE_URL", "")).rstrip("/"),
        "key": _resolve(llm_cfg.get("api_key"), env) or env.get("AIGATEWAY_API_KEY", ""),
    }


_DEFAULT_OPENCODE_URL = "http://127.0.0.1:4096"


def _mcp_url_check() -> dict:
    """MCP URL consistency: opencode.json mcp.agentstore.url port vs port file (drift → auto-heal on start)"""
    import json as _json
    import re as _re

    from agentstore_cli.commands.setup import _find_opencode_config

    cfg_path = _find_opencode_config(Path.cwd(), None)
    if not cfg_path or not cfg_path.exists():
        return _check(
            "MCP URL consistency", True, "opencode.json has no agentstore mcp configured (ignore if not needed)"
        )
    try:
        cfg = _json.loads(cfg_path.read_text(encoding="utf-8"))
        url = ((cfg.get("mcp") or {}).get("agentstore") or {}).get("url", "")
        if not url:
            return _check(
                "MCP URL consistency", True, "opencode.json has no agentstore mcp configured (ignore if not needed)"
            )
        m = _re.match(r"^https?://[^/]+:(\d+)/", url)
        cfg_port = int(m.group(1)) if m else None
        actual = daemon.default_port()
        if cfg_port == actual:
            return _check("MCP URL consistency", True, f"Ports match ({actual})")
        return _check(
            "MCP URL consistency",
            False,
            f"opencode.json has {cfg_port}, actual service at {actual} — agentstore start will self-heal, "
            f"or use agentstore setup --write",
        )
    except Exception as e:
        return _check("MCP URL consistency", False, f"Failed to read opencode.json: {e}")


def _opencode_check(cfg_path: str, cli_url: str) -> dict:
    """opencode serve check (config-driven): skip if sync not enabled; URL = CLI explicit param > config > default 4096

    Any long-running serve instance works — opencode session storage is user-level global,
    independent of serve start directory/port.
    """
    sync_cfg = {}
    try:
        import yaml

        if os.path.exists(cfg_path):
            sync_cfg = (yaml.safe_load(open(cfg_path)) or {}).get("sync", {}) or {}
    except Exception:
        sync_cfg = {}
    cli_overridden = cli_url != _DEFAULT_OPENCODE_URL
    if not sync_cfg.get("enabled", False) and not cli_overridden:
        return _check("opencode serve", True, "Sync not enabled (sync.enabled: false), skipping check")
    url = cli_url if cli_overridden else None
    if not url:
        targets = sync_cfg.get("targets")
        if targets:
            url = (
                (targets[0] if isinstance(targets[0], str) else targets[0].get("url", "")).rstrip("/")
                if targets
                else ""
            )
        if not url:
            url = sync_cfg.get("opencode_url") or _DEFAULT_OPENCODE_URL
    try:
        resp = httpx.get(f"{url}/session", params={"directory": "/tmp"}, timeout=3)
        if resp.status_code != 200:
            return _check("opencode serve", False, f"{url} HTTP {resp.status_code}", warn=True)
        # Source annotation: agentstore bootstrapped vs external serve (bootstrapped one is co-shutdown when service
        # stops)
        from agentstore.sync_service import read_boot_record

        boot = read_boot_record()
        if boot and boot.get("url") == url:
            try:
                os.kill(boot["pid"], 0)
                return _check("opencode serve", True, f"{url} (agentstore bootstrapped, pid={boot['pid']})")
            except OSError:
                pass
        return _check("opencode serve", True, f"{url} (external serve)")
    except httpx.HTTPError:
        return _check(
            "opencode serve",
            False,
            f"{url} unreachable — agentstore will auto-detect/bootstrap one when sync is enabled"
            f" (start from any directory, session storage is user-level global); or manually: opencode serve --port 4096",
            warn=True,
        )


def _s3_check(cfg_path: str, env: dict) -> dict | None:
    """S3 bucket connectivity check (head_bucket); local backend returns hint, no credentials returns None (credential item already reported)"""
    st = _s3_settings(cfg_path, env)
    if st["backend"] == "local":
        return _check("S3 bucket", True, "Local storage mode (local backend), no bucket needed")
    if not st["ak"]:
        return None
    try:
        import boto3
        from botocore.config import Config

        s3 = boto3.client(
            "s3",
            endpoint_url=st["endpoint"] or None,
            region_name=st["region"],
            aws_access_key_id=st["ak"],
            aws_secret_access_key=st["sk"],
            config=Config(s3={"payload_signing_enabled": False}, request_checksum_calculation="when_required"),
        )
        s3.head_bucket(Bucket=st["bucket"])
        return _check(f"S3 bucket ({st['bucket']})", True, "Read/write ok")
    except Exception as e:
        return _check(f"S3 bucket ({st['bucket']})", False, str(e)[:80])


def run(
    url: str = typer.Option(None, "--url", "-u", help="AgentStore service address"),
    opencode_url: str = typer.Option("http://127.0.0.1:4096", "--opencode-url", help="opencode serve address"),
):
    """Environment health check: credentials/service/LLM/S3/opencode serve connectivity"""
    checks = []

    # 1. Credentials (shell env first, fallback ~/.agentstore/exports file)
    env = _load_exports_with_fallback()
    ak = env.get("VECTOR_ACCESS_KEY")
    if ak and "enter here" not in ak:
        checks.append(_check("Credentials exports (VECTOR_ACCESS_KEY)", True, "Set"))
    elif ak:
        checks.append(
            _check(
                "Credentials exports (VECTOR_ACCESS_KEY)",
                False,
                "File exists but still has placeholder — edit ~/.agentstore/exports with real AK/SK",
            )
        )
    else:
        checks.append(
            _check(
                "Credentials exports (VECTOR_ACCESS_KEY)",
                False,
                "Not set — source exports or edit ~/.agentstore/exports",
            )
        )
    cfg_path = os.environ.get("AGENTSTORE_CONFIG", os.path.expanduser("~/.agentstore/config.yaml"))
    _s3 = _s3_settings(cfg_path, env)
    endpoint = _s3["endpoint"]
    checks.append(_check("S3 endpoint", bool(endpoint), endpoint or "Not set"))

    # 2. AgentStore service (validate /health response identity to avoid false positive when port is occupied by other
    # service)
    from agentstore_cli.client import resolve_url

    base = resolve_url(url)
    try:
        resp = httpx.get(f"{base}/health", timeout=3)
        if resp.status_code != 200:
            checks.append(_check("AgentStore service", False, f"{base} HTTP {resp.status_code}"))
        else:
            body = resp.json()
            if body.get("service") == "agentstore":
                checks.append(_check("AgentStore service", True, f"{base} ({body.get('version', '?')})"))
            else:
                checks.append(
                    _check(
                        "AgentStore service",
                        False,
                        f"⚠️ {base} occupied by other service (not AgentStore) — use agentstore start --port <other port>",
                    )
                )
    except httpx.HTTPError:
        checks.append(_check("AgentStore service", False, f"{base} unreachable (run agentstore start)"))

    # 3. LLM/Embedding endpoint (check by actual configured provider)
    from agentstore.llm_client import AgentStoreConfig

    cfg_path = os.path.expanduser("~/.agentstore/config.yaml")
    try:
        cfg = AgentStoreConfig(cfg_path) if os.path.exists(cfg_path) else None
    except Exception:
        cfg = None
    llm_cfg = (cfg.llm.get("config") or {}) if cfg else {}
    emb_cfg = (cfg.embedder.get("config") or {}) if cfg else {}
    provider = (cfg.llm.get("provider") if cfg else None) or "ollama"
    if provider == "ollama":
        ollama_url = (llm_cfg.get("ollama_base_url") or "http://127.0.0.1:11434").rstrip("/")
        try:
            resp = httpx.get(f"{ollama_url}/api/tags", timeout=3)
            models = [m.get("name", "") for m in resp.json().get("models", [])]
            need = {llm_cfg.get("model", ""), emb_cfg.get("model", "")} - {""}
            missing = [m for m in sorted(need) if not any(x == m or x.split(":")[0] == m.split(":")[0] for x in models)]
            ok = resp.status_code == 200 and not missing
            detail = (
                f"{ollama_url} ({len(models)} models"
                + (f", missing: {', '.join(missing)}" if missing else ", all required models present")
                + ")"
            )
            checks.append(_check("Ollama (LLM/Embedding)", ok, detail))
        except httpx.HTTPError:
            checks.append(
                _check(
                    "Ollama (LLM/Embedding)",
                    False,
                    f"{ollama_url} unreachable — install Ollama then: ollama pull qwen3 && ollama pull qwen3-embedding:4b",
                )
            )
    else:
        llm = _llm_settings(llm_cfg, env)
        llm_base = llm["base"]
        if llm_base:
            try:
                resp = httpx.get(
                    f"{llm_base}/v1/models",
                    timeout=5,
                    headers={"Authorization": f"Bearer {llm['key']}"},
                )
                ok = resp.status_code == 200
                checks.append(_check("LLM endpoint", ok, llm_base + ("" if ok else f" HTTP {resp.status_code}")))
            except httpx.HTTPError as e:
                checks.append(_check("LLM endpoint", False, f"{llm_base} unreachable: {e}"))
        else:
            checks.append(_check("LLM endpoint", False, "openai_base_url not configured"))

    # 3.5 embedder dependency pre-check (fastembed is optional extra, not included in default portable runtime package)
    emb_provider = (cfg.embedder.get("provider") if cfg else None) or "ollama"
    if emb_provider == "fastembed":
        try:
            import fastembed  # noqa: F401

            checks.append(_check("fastembed dependency", True, "Installed"))
        except ImportError:
            checks.append(
                _check(
                    "fastembed dependency",
                    False,
                    "Not installed — pip track: uv tool install 'agentstore[fastembed]'; portable runtime package includes it"
                    " (old package needs replacement). First use requires model weight download, "
                    "add HF_ENDPOINT: https://hf-mirror.com in config.yaml env section",
                )
            )
        checks.append(_fastembed_cache_check(emb_cfg))

    # 4. S3 bucket connectivity (boto3 head_bucket) — same source as service (config.yaml literals first)
    s3_result = _s3_check(cfg_path, env)
    if s3_result:
        checks.append(s3_result)

    # 5. opencode serve (config-driven: skip if sync not enabled; URL = CLI param > config > default 4096)
    checks.append(_opencode_check(cfg_path, opencode_url))

    # 5.5 MCP URL consistency (opencode.json mcp.agentstore.url port vs actual service port; auto-heal on start)
    checks.append(_mcp_url_check())

    # 5.6 Codex integration (informational; absence is a warning, not a failure — codex is optional)
    try:
        from agentstore_cli.commands import codex_setup

        for name, ok, detail in codex_setup.doctor_codex():
            checks.append({"name": f"codex: {name}", "ok": ok, "detail": detail, "warn": not ok})
    except Exception as e:
        checks.append({"name": "codex: integration checks", "ok": False, "detail": f"check failed: {e}", "warn": True})

    table = make_table(title="AgentStore Environment Health Check")
    table.add_column("Item", overflow="fold")
    table.add_column("Status", width=6)
    table.add_column("Detail", overflow="fold")
    for c in checks:
        if c["ok"]:
            mark = "[green]✅[/green]"
        elif c.get("warn"):
            mark = "[yellow]⚠️[/yellow]"
        else:
            mark = "[red]❌[/red]"
        table.add_row(c["name"], mark, c["detail"])
    console.print(table)

    # Config source hint: exports file exists indicates shadowing relationship (literals take config.yaml, exports only
    # resolve ${VAR})
    from agentstore_cli.daemon import _state_dir

    if (_state_dir() / "exports").exists():
        console.print(
            "[dim]Tip: ~/.agentstore/exports exists (dev channel) — S3/bucket literals take config.yaml, "
            "exports only resolve ${VAR} placeholders in config[/dim]"
        )

    # Warning items don't affect exit code; only non-warning failures cause exit 1
    if not all(c["ok"] or c.get("warn") for c in checks):
        raise typer.Exit(1)
