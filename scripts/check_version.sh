#!/usr/bin/env bash
# Version consistency check (CI lint job + local make lint): version strings in both docs must match
#   1. pyproject.toml [project] version (baseline - single source of truth)
#   2. CHANGELOG.md latest ## [x.y.z] heading
#   3. docs/{en,zh}/developer/architecture.md header "> Version: x.y.z"
#   4. docs/{en,zh}/user/api.md health example "version":"x.y.z"
#   5. docs/{en,zh}/user/api.md header "> Version x.y.z" (added after a bump changed #4 but
#      missed this spot and no gate caught it - coverage gap in the hand-enumerated list)
#
# Code carries NO hardcoded version: api_server.py (FastAPI app +
# /health) and agentstore_cli/__init__.py resolve importlib.metadata.version("agentstore")
# at runtime, so the old greps 2/3/4 matched nothing and `set -e` killed this script
# silently. A final guard fails the check if a hardcoded app version is ever reintroduced.
# Exit code: 0 = consistent; 1 = mismatch (stderr prints each value)
set -euo pipefail
cd "$(dirname "$0")/.."

PY_VER=$(grep -m1 '^version' pyproject.toml | sed 's/.*"\(.*\)".*/\1/')
CHANGELOG_VER=$(grep '^## \[' CHANGELOG.md | grep -v '\[Unreleased\]' | head -1 | sed 's/.*\[\(.*\)\].*/\1/')
ARCH_VER=$(grep -m1 '^> Version:' docs/en/developer/architecture.md | sed 's/^> Version: \([0-9.]*\).*/\1/')
ARCH_ZH_VER=$(grep -m1 '^> Version:' docs/zh/developer/architecture.md | sed 's/^> Version: \([0-9.]*\).*/\1/')
API_DOC_VER=$(grep -m1 '"version":"' docs/en/user/api.md | sed 's/.*"version":"\([^"]*\)".*/\1/')
API_DOC_HDR_VER=$(grep -m1 '^> Version ' docs/en/user/api.md | sed 's/^> Version \([0-9]*\.[0-9]*\.[0-9]*\).*/\1/')
API_ZH_VER=$(grep -m1 '"version":"' docs/zh/user/api.md | sed 's/.*"version":"\([^"]*\)".*/\1/')
API_ZH_HDR_VER=$(grep -m1 '^> Version ' docs/zh/user/api.md | sed 's/^> Version \([0-9]*\.[0-9]*\.[0-9]*\).*/\1/')

FAIL=0
check() {
    if [[ "$1" == "$PY_VER" ]]; then
        echo "✅ $2: $1"
    else
        echo "❌ $2: $1 (≠ pyproject $PY_VER)" >&2
        FAIL=1
    fi
}

echo "Baseline (pyproject.toml): ${PY_VER}"
check "${CHANGELOG_VER}" "CHANGELOG latest version"
check "${ARCH_VER}" "en architecture.md Version"
check "${ARCH_ZH_VER}" "zh architecture.md Version"
check "${API_DOC_VER}" "en api.md health example version"
check "${API_DOC_HDR_VER}" "en api.md header version"
check "${API_ZH_VER}" "zh api.md health example version"
check "${API_ZH_HDR_VER}" "zh api.md header version"

# Guard: app version must stay metadata-driven - fail if a hardcoded literal is reintroduced
# (FastAPI(version="x.y.z") or __version__ = "x.y.z"; the "dev" PackageNotFoundError fallback is fine)
if grep -nE 'FastAPI\(title="AgentStore", version="[0-9]' api_server.py; then
    echo "FAIL: api_server.py hardcodes FastAPI version - must stay importlib.metadata-driven" >&2
    FAIL=1
fi
if grep -nE '__version__\s*=\s*"[0-9]' agentstore_cli/__init__.py; then
    echo "FAIL: agentstore_cli/__init__.py hardcodes __version__ - must stay importlib.metadata-driven" >&2
    FAIL=1
fi

exit ${FAIL}
