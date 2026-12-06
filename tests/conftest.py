"""pytest global fixtures: preload exports before tests (AIGATEWAY_* env injection)

Load order: repo-root exports > ~/.agentstore/exports (skipped if neither exists;
gateway-dependent tests will fail with a hint to configure AIGATEWAY_*).
"""

import os
from pathlib import Path

import pytest


def _load_exports_file(path: Path) -> dict:
    env = {}
    if not path.exists():
        return env
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line.startswith("export "):
            continue
        kv = line[len("export ") :]
        if "=" not in kv:
            continue
        k, v = kv.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


@pytest.fixture(scope="session", autouse=True)
def _exports_env():
    repo_exports = Path(__file__).resolve().parent.parent / "exports"
    user_exports = Path.home() / ".agentstore" / "exports"
    env = {}
    env.update(_load_exports_file(user_exports))
    env.update(_load_exports_file(repo_exports))  # repo first (dev environment)
    for k, v in env.items():
        os.environ.setdefault(k, v)
    # fastembed offline mode + durable cache (/tmp has cleanup policies; models stay out of /tmp)
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault(
        "FASTEMBED_CACHE_PATH",
        str(Path.home() / ".cache" / "agentstore-fastembed"),
    )
    yield
