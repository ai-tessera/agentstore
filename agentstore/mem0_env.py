"""Bootstrap mem0 environment before any `mem0` import.

mem0 reads `MEM0_DIR` (local state root) and `MEM0_TELEMETRY` at module import
time. AgentStore keeps all mem0 local state under `~/.agentstore/.mem0/` and
disables telemetry by default; both must be in the environment before the first
`import mem0`. Shell env takes precedence over `config.yaml` `env`, which takes
precedence over these defaults.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping
from pathlib import Path

import yaml

DEFAULT_MEM0_TELEMETRY = "false"


def _environment(environ: Mapping[str, str] | MutableMapping[str, str] | None) -> MutableMapping[str, str]:
    return os.environ if environ is None else environ  # type: ignore[return-value]


def _home_dir(environ: Mapping[str, str]) -> Path:
    return Path(environ.get("HOME") or os.path.expanduser("~"))


def default_mem0_dir(environ: Mapping[str, str] | None = None) -> str:
    """Default local state directory for mem0: `~/.agentstore/.mem0`."""
    return str(_home_dir(_environment(environ)) / ".agentstore" / ".mem0")


def resolve_config_path(environ: Mapping[str, str] | None = None) -> Path | None:
    """Find the config.yaml used for bootstrap env injection.

    Order mirrors the service: `$AGENTSTORE_CONFIG` (when it exists), then
    `~/.agentstore/config.yaml`, then `./config.yaml`.
    """
    env = _environment(environ)
    override = (env.get("AGENTSTORE_CONFIG") or "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return candidate
    user_config = _home_dir(env) / ".agentstore" / "config.yaml"
    if user_config.is_file():
        return user_config
    cwd_config = Path("config.yaml")
    if cwd_config.is_file():
        return cwd_config.resolve()
    return None


def configure_mem0_environment(
    config_path: str | os.PathLike[str] | None = None,
    *,
    environ: MutableMapping[str, str] | None = None,
) -> None:
    """Inject config `env`, then AgentStore defaults for mem0, into the environment.

    Must be called before importing `mem0`. Existing shell variables are never
    overwritten (`setdefault` semantics). Invalid or missing config files are
    ignored here; normal config loading reports those errors later.
    """
    env = _environment(environ)
    path = Path(config_path) if config_path is not None else resolve_config_path(env)
    if path is not None:
        try:
            with open(path, encoding="utf-8") as f:
                raw = yaml.safe_load(f)
        except (OSError, yaml.YAMLError):
            raw = None
        if isinstance(raw, dict):
            cfg_env = raw.get("env")
            if isinstance(cfg_env, dict):
                for key, value in cfg_env.items():
                    if key is None or value is None:
                        continue
                    env.setdefault(str(key), str(value))

    if not (env.get("MEM0_TELEMETRY") or "").strip():
        env["MEM0_TELEMETRY"] = DEFAULT_MEM0_TELEMETRY
    if not (env.get("MEM0_DIR") or "").strip():
        env["MEM0_DIR"] = default_mem0_dir(env)
