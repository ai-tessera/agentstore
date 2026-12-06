"""Plugin manifest (.agentstore-plugin.json) — schema, atomic I/O, semver range evaluation.

Each installed plugin directory (~/.agentstore/plugins/<name>/) carries a manifest written
at install time, recording provenance and compatibility constraints:

    {
      "name": "@agentstore/opencode-plugin",
      "version": "0.1.0",
      "installed_at": "2026-11-22T10:00:00+08:00",
      "source": "bundled:0.0.1",               // bundled:<installer version> | npm:<spec>
      "agentstore_min_version": "0.0.1",       // service below this => hard block
      "host": {"agent": "opencode", "constraint": ">=1.19.0 <2.0.0"}
    }

Design notes:
- Zero new dependencies: the constraint grammar we emit is a fixed AND-of-comparators
  (">=a.b.c <d.e.f"), so a ~40-line evaluator replaces the `packaging` library (which is
  only transitively present and not guaranteed in the portable runtime).
- The opencode/zl native `engines.opencode` gate fires ONLY for npm-source plugins
  (opencode loader.ts: "file plugins are treated as local development code"), so the
  manifest's host constraint is enforced CLI-side (`agentstore plugin` commands); the
  package.json engines field is written for documentation/future npm distribution.
- I/O follows the kmem.py pattern: tolerant reads (corrupt/non-dict => None, never crash)
  and atomic writes (tmp file + os.replace).
"""

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

MANIFEST_NAME = ".agentstore-plugin.json"

# Default host constraint (opencode). Agents may override via their descriptor's
# "host_constraint" (zl pins its own brand version: >=1.7.1 — `zl --version` and
# `zl serve` /global/health only report the brand version, the underlying opencode
# version is not exposed by any machine-readable channel, verified 2026-11-22).
HOST_CONSTRAINT = ">=1.19.0 <2.0.0"

_VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-+].*)?$")
_COMPARATOR_RE = re.compile(r"^(>=|<=|==|!=|>|<)\s*(\S+)$")


def parse_version(text: str) -> tuple[int, int, int] | None:
    """Parse '1.19.4' / 'v2.0' / '1.2.3-rc1' into (major, minor, patch); None when invalid."""
    if not isinstance(text, str):
        return None
    m = _VERSION_RE.match(text.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0))


def satisfies(version: str, constraint: str) -> bool | None:
    """Evaluate `version` against a space-separated AND of comparators (e.g. '>=1.19.0 <2.0.0').

    Returns True/False when decidable, None when the version or any comparator is
    unparseable (caller treats None as "unknown", never as silent pass/fail). An empty
    constraint is vacuously True.
    """
    v = parse_version(version)
    if v is None:
        return None
    constraint = (constraint or "").strip()
    if not constraint:
        return True
    for token in constraint.split():
        m = _COMPARATOR_RE.match(token)
        if not m:
            return None
        bound = parse_version(m.group(2))
        if bound is None:
            return None
        op = m.group(1)
        ok = {
            ">=": v >= bound,
            "<=": v <= bound,
            ">": v > bound,
            "<": v < bound,
            "==": v == bound,
            "!=": v != bound,
        }[op]
        if not ok:
            return False
    return True


def make_manifest(
    name: str,
    version: str,
    source: str,
    agentstore_min_version: str,
    host_agent: str,
    host_constraint: str = HOST_CONSTRAINT,
) -> dict:
    """Build a manifest dict (installed_at stamped now, local time)."""
    return {
        "name": name,
        "version": version,
        "installed_at": datetime.now(UTC).astimezone().isoformat(timespec="seconds"),
        "source": source,
        "agentstore_min_version": agentstore_min_version,
        "host": {"agent": host_agent, "constraint": host_constraint},
    }


def read_manifest(plugin_dir: Path) -> dict | None:
    """Read <plugin_dir>/.agentstore-plugin.json; None when missing/corrupt/non-dict."""
    p = Path(plugin_dir) / MANIFEST_NAME
    if not p.exists():
        return None
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return m if isinstance(m, dict) else None


def write_manifest(plugin_dir: Path, manifest: dict):
    """Atomic write (tmp + os.replace, same crash-safety pattern as kmem state)."""
    plugin_dir = Path(plugin_dir)
    plugin_dir.mkdir(parents=True, exist_ok=True)
    target = plugin_dir / MANIFEST_NAME
    tmp = plugin_dir / (MANIFEST_NAME + ".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
