"""Agent integration descriptors — declarative engine for config merge / reverse-merge.

Each agent (opencode, zl, ...) owns a JSON descriptor in agent_specs/<agent>.json that
declares everything setup/uninstall needs; agent-specific Python branches are replaced
by this engine (pland #36 T3). Descriptor schema (v1):

    {
      "agent": "opencode",
      "display_name": "OpenCode",
      "config_candidates": ["{cwd}/opencode.json", "{home}/.config/opencode/opencode.json"],
      "config_create": "never" | "if_binary",   // if_binary: return candidates[0] when the
                                                // host binary exists even if config doesn't
      "binary_probe": "{home}/.zhanlu/bin/zl" | null,
      "version_probe": {"command": ["opencode", "--version"], "constraint_enforced": true},
      "plugin_dir": "{state}/plugins/opencode",
      "marker": "opencode",                     // .agentstore-agent marker content
      "merge": [ops],                           // applied by setup
      "reverse_merge": [ops],                   // applied by uninstall
      "governance": {"on_setup": "kmem.disable", "on_uninstall": "kmem.restore"}
    }

Template vars in any string value: {cwd} {home} {state} {mcp_url} {plugin_dir}.

Merge ops (in order):
  {"op": "set_default",   "path": "$schema", "value": ...}         // set when absent
  {"op": "set",           "path": "mcp.agentstore", "value": ...}  // force overwrite
  {"op": "append_unique", "path": "plugin", "value": ...}          // append if not present

Reverse-merge ops (in order; empty parent containers are pruned, root excluded):
  {"op": "remove",          "path": "mcp.agentstore"}
  {"op": "remove_if_value", "path": "share", "value": "disabled"}  // only when value matches
  {"op": "remove_item",     "path": "plugin", "value": ...}        // all matching list items
  {"op": "remove_item_contains", "path": "plugin", "value": "/.agentstore/plugins/opencode"}
    // substring match — removes entries pointing into our plugin dir even when the absolute
    // home prefix drifted across installs/platforms (e.g. a stale "/home/hehe/..." entry on
    // macOS where the current home is "/Users/hehe"; live incident 2026-11-23).

Behavior parity anchors: tests/test_setup.py + tests/test_uninstall.py exercise the legacy
wrappers which now delegate here; tests/test_agent_integration.py pins exact expected dicts.
Equivalence was verified against the legacy functions on a 7-case input matrix before rewiring.

One intentional micro-deviation (pathological input only): reverse_merge leaves a NON-LIST
`plugin` value untouched, while the legacy list-comprehension corrupted it into a char list
(["n","o",...]). Preserving malformed-but-unknown data beats corrupting it during uninstall;
real opencode/zl configs always declare plugin as a list. merge keeps exact legacy behavior
(list(...) passthrough) since it preserves the original content.
"""

import copy
import importlib
import json
import shutil
import subprocess
from pathlib import Path

SPECS_DIR = Path(__file__).resolve().parent / "agent_specs"

# Governance actions are resolved by name (no eval): descriptor strings map to callables.
_GOVERNANCE_ACTIONS = {
    "kmem.disable": ("agentstore_cli.commands.kmem", "disable_projects"),
    "kmem.restore": ("agentstore_cli.commands.kmem", "restore_projects"),
}


def load_spec(agent: str) -> dict:
    """Load agent_specs/<agent>.json; KeyError for unknown agents, ValueError for malformed files."""
    p = SPECS_DIR / f"{agent}.json"
    if not p.exists():
        raise KeyError(f"unknown agent integration spec: {agent} (expected {p})")
    spec = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or spec.get("agent") != agent:
        raise ValueError(f"malformed agent spec {p}: top-level object with agent=='{agent}' required")
    return spec


def list_agents() -> list[str]:
    """All agent names with a descriptor file."""
    return sorted(p.stem for p in SPECS_DIR.glob("*.json"))


def _mcp_url() -> str:
    """MCP service address: reads ~/.agentstore/agentstore.port (last used port), defaults to 8080"""
    from agentstore_cli import daemon

    return f"http://127.0.0.1:{daemon.default_port()}/mcp/"


def _ctx(spec: dict, cwd: Path | None = None) -> dict:
    """Template variable context (home evaluated at call time to support test HOME replacement)."""
    home = Path.home()
    base = {
        "cwd": str(cwd or Path.cwd()),
        "home": str(home),
        "state": str(home / ".agentstore"),
        "mcp_url": _mcp_url(),
    }
    base["plugin_dir"] = _render(spec["plugin_dir"], base)
    return base


def _render(value, ctx: dict):
    """Recursively substitute {var} templates in strings (dict/list values traversed)."""
    if isinstance(value, str):
        for k, v in ctx.items():
            value = value.replace("{" + k + "}", v)
        return value
    if isinstance(value, dict):
        return {k: _render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_render(v, ctx) for v in value]
    return value


def plugin_dir(spec: dict, cwd: Path | None = None) -> Path:
    return Path(_ctx(spec, cwd)["plugin_dir"])


def find_config(spec: dict, explicit: str | None, cwd: Path | None = None) -> Path | None:
    """explicit path > first existing candidate > (config_create == if_binary and binary present
    => candidates[0], setup will create it) > None."""
    if explicit:
        return Path(explicit)
    ctx = _ctx(spec, cwd)
    candidates = [Path(_render(c, ctx)) for c in spec.get("config_candidates", [])]
    for c in candidates:
        if c.exists():
            return c
    probe = spec.get("binary_probe")
    if spec.get("config_create") == "if_binary" and candidates and probe:
        if Path(_render(probe, ctx)).exists():
            return candidates[0]
    return None


def probe_host_version(spec: dict, timeout: float = 5.0) -> str | None:
    """Run version_probe.command and return the trimmed first line; None when undetectable.

    The binary need not be on PATH: binary_probe (e.g. ~/.zhanlu/bin/zl) is the fallback.
    """
    probe = spec.get("version_probe") or {}
    cmd = probe.get("command")
    if not cmd:
        return None
    exe = shutil.which(cmd[0])
    if exe is None and spec.get("binary_probe"):
        candidate = Path(_render(spec["binary_probe"], _ctx(spec)))
        if candidate.exists():
            exe = str(candidate)
    if exe is None:
        return None
    try:
        out = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = (out.stdout or out.stderr).strip().splitlines()
    return line[0].strip() if line and out.returncode == 0 else None


def _get_parent(container: dict, keys: list[str], create: bool = False) -> dict | None:
    cur = container
    for k in keys:
        if not isinstance(cur, dict):
            return None
        if k not in cur:
            if not create:
                return None
            cur[k] = {}
        cur = cur[k]
    return cur if isinstance(cur, dict) else None


def merge_config(spec: dict, existing: dict, cwd: Path | None = None) -> dict:
    """Apply the spec's merge ops to a config dict (input deep-copied, never mutated)."""
    ctx = _ctx(spec, cwd)
    result = copy.deepcopy(existing)
    for op in spec.get("merge", []):
        keys = op["path"].split(".")
        value = _render(op.get("value"), ctx)
        kind = op["op"]
        if kind == "set_default":
            parent = _get_parent(result, keys[:-1], create=True)
            if keys[-1] not in parent:
                parent[keys[-1]] = value
        elif kind == "set":
            parent = _get_parent(result, keys[:-1], create=True)
            parent[keys[-1]] = value
        elif kind == "append_unique":
            parent = _get_parent(result, keys[:-1], create=True)
            items = list(parent.get(keys[-1], []))
            if value not in items:
                items.append(value)
            parent[keys[-1]] = items
        else:
            raise ValueError(f"unknown merge op: {kind}")
    return result


def _prune_empty(root: dict, keys: list[str]):
    """Remove empty dict/list containers along `keys`, deepest first (root itself kept)."""
    for depth in range(len(keys), 0, -1):
        parent = root if depth == 1 else _get_parent(root, keys[: depth - 1])
        if not isinstance(parent, dict):
            return
        child = parent.get(keys[depth - 1])
        if isinstance(child, (dict, list)) and not child:
            parent.pop(keys[depth - 1], None)
        else:
            return


def _remove_key(root: dict, keys: list[str]):
    parent = root if len(keys) == 1 else _get_parent(root, keys[:-1])
    if isinstance(parent, dict):
        parent.pop(keys[-1], None)
        _prune_empty(root, keys[:-1])


def reverse_merge_config(spec: dict, existing: dict, cwd: Path | None = None) -> dict:
    """Apply the spec's reverse_merge ops (input deep-copied, never mutated)."""
    ctx = _ctx(spec, cwd)
    result = copy.deepcopy(existing)
    for op in spec.get("reverse_merge", []):
        keys = op["path"].split(".")
        kind = op["op"]
        if kind == "remove":
            _remove_key(result, keys)
        elif kind == "remove_if_value":
            value = _render(op.get("value"), ctx)
            parent = result if len(keys) == 1 else _get_parent(result, keys[:-1])
            if isinstance(parent, dict) and parent.get(keys[-1]) == value:
                parent.pop(keys[-1], None)
                _prune_empty(result, keys[:-1])
        elif kind == "remove_item":
            value = _render(op.get("value"), ctx)
            parent = result if len(keys) == 1 else _get_parent(result, keys[:-1])
            if isinstance(parent, dict) and isinstance(parent.get(keys[-1]), list):
                parent[keys[-1]] = [p for p in parent[keys[-1]] if p != value]
                _prune_empty(result, keys[:-1] if len(keys) > 1 else [keys[-1]])
        elif kind == "remove_item_contains":
            needle = _render(op.get("value"), ctx)
            parent = result if len(keys) == 1 else _get_parent(result, keys[:-1])
            if isinstance(parent, dict) and isinstance(parent.get(keys[-1]), list):
                parent[keys[-1]] = [p for p in parent[keys[-1]] if not (isinstance(p, str) and needle in p)]
                _prune_empty(result, keys[:-1] if len(keys) > 1 else [keys[-1]])
        else:
            raise ValueError(f"unknown reverse_merge op: {kind}")
    return result


def run_governance(spec: dict, hook: str):
    """Run the governance action declared for `hook` (on_setup/on_uninstall); None when undeclared.

    Actions resolve through the static registry (descriptor strings are never eval'd).
    Raises KeyError for an unregistered action name (descriptor bug surfaces loudly).
    """
    name = (spec.get("governance") or {}).get(hook)
    if not name:
        return None
    module_name, func_name = _GOVERNANCE_ACTIONS[name]
    func = getattr(importlib.import_module(module_name), func_name)
    return func()
