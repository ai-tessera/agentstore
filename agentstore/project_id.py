"""Server-side project (app_id) resolution from a working directory.

Mirrors the opencode plugin's client-side getProjectId logic
(opencode-mem0.ts): git remote origin -> parse owner-repo -> git toplevel
basename -> directory basename. Never raises; always returns a usable scope.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess

logger = logging.getLogger(__name__)

# Same semantics as the plugin's parseProjectFromRemote:
#   https://host/owner/repo.git | git@host:owner/repo | ssh://git@host/owner/repo/
# -> "owner-repo"
_REMOTE_RE = re.compile(r"[:/]([^/:]+)/([^/:]+?)(?:\.git)?/?$")

_GIT_TIMEOUT_SEC = 2


def parse_project_from_remote(remote: str) -> str | None:
    """Extract "owner-repo" from a git remote URL; None if unparseable."""
    match = _REMOTE_RE.search(remote.strip())
    return f"{match.group(1)}-{match.group(2)}" if match else None


def _git(directory: str, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", directory, *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SEC,
        )
        if result.returncode == 0:
            return result.stdout.strip() or None
    except Exception as e:  # git missing, timeout, not a repo, ...
        logger.debug(f"git {' '.join(args)} in {directory} failed: {e}")
    return None


def resolve_app_id(directory: str | None) -> str | None:
    """Resolve the project scope (app_id) for a working directory.

    Order: git remote origin -> git repo root basename -> directory basename.
    Returns None only when directory itself is empty/None.
    """
    if not directory:
        return None
    directory = os.path.abspath(os.path.expanduser(directory))
    remote = _git(directory, "remote", "get-url", "origin")
    if remote:
        project = parse_project_from_remote(remote)
        if project:
            return project
    top = _git(directory, "rev-parse", "--show-toplevel")
    if top:
        return os.path.basename(top)
    return os.path.basename(directory.rstrip(os.sep)) or None
