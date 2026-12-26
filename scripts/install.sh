#!/usr/bin/env bash
# AgentStore one-shot install (lightweight: deps resolved via mirror)
# Usage: ./install.sh [--mirror URL]
set -euo pipefail

# Portable substitute for GNU timeout: macOS lacks timeout (coreutils only) — use if available, fall back to gtimeout, else run directly
if command -v timeout >/dev/null 2>&1; then
  _timeout() { timeout "$@"; }
elif command -v gtimeout >/dev/null 2>&1; then
  _timeout() { gtimeout "$@"; }
else
  _timeout() { shift; "$@"; }
fi

MIRROR="https://pypi.tuna.tsinghua.edu.cn/simple"
if [[ "${1:-}" == "--mirror" && -n "${2:-}" ]]; then
    MIRROR="$2"
fi

HERE="$(cd "$(dirname "$0")" && pwd)"
STATE="${HOME}/.agentstore"

echo "=== AgentStore installation ==="

# 1. Detect uv
if ! command -v uv >/dev/null 2>&1; then
    echo "❌ uv not found. Please install it first:"
    echo "   curl -LsSf https://astral.sh/uv/install.sh | sh"
    exit 1
fi

# 2. Install agentstore CLI (uv tool, isolated env, auto-on-PATH)
# [fastembed] extra is installed by default: the embedder fastembed path must work out of the box
# (release smoke uses a fastembed config; manual pip-inject workarounds were a recurring pain point)
WHEEL=$(ls "${HERE}"/agentstore-*.whl | head -1)
echo "--- installing ${WHEEL}[fastembed] (mirror: ${MIRROR}) ---"
uv tool install --index-url "${MIRROR}" "${WHEEL}[fastembed]"

# 3. Plugin → ~/.agentstore/plugins/opencode (with npm deps; OpenCode resolves at plugin-load time)
mkdir -p "${STATE}/plugins"
rm -rf "${STATE}/plugins/opencode"
cp -r "${HERE}/plugins/opencode" "${STATE}/plugins/opencode"
echo "plugin installed → ${STATE}/plugins/opencode"

# 3.1 Install plugin npm dependencies (@opencode-ai/plugin, mem0ai; missing deps cause silent plugin load failure)
if command -v bun >/dev/null 2>&1; then
    (cd "${STATE}/plugins/opencode" && _timeout 180 bun install --no-progress >/dev/null 2>&1) && echo "plugin dependencies installed (bun)"
elif command -v npm >/dev/null 2>&1; then
    # registry.npmjs.org may be unreachable from mainland China: try default first (timeout-bounded), fall back to npmmirror
    NPM_REG="${NPM_REGISTRY:-https://registry.npmjs.org}"
    if (cd "${STATE}/plugins/opencode" && _timeout 120 npm install --omit=dev --no-audit --no-fund --loglevel=error --registry="${NPM_REG}" >/dev/null 2>&1); then
        echo "plugin dependencies installed (npm)"
    elif (cd "${STATE}/plugins/opencode" && _timeout 180 npm install --omit=dev --no-audit --no-fund --loglevel=error --registry=https://registry.npmmirror.com >/dev/null 2>&1); then
        echo "plugin dependencies installed (npm, npmmirror fallback)"
    else
        echo "⚠️ plugin dependency install failed (default registry and npmmirror both failed), please run: cd ${STATE}/plugins/opencode && npm install"
    fi
else
    echo "⚠️ bun/npm not found, please run: cd ${STATE}/plugins/opencode && bun install (or npm install)"
fi

# 4. Config templates (do not overwrite existing)
if [[ ! -f "${STATE}/config.yaml" ]]; then
    cp "${HERE}/config/config.yaml.example" "${STATE}/config.yaml"
    echo "config template → ${STATE}/config.yaml"
fi
# Plan A: credentials are maintained in config.yaml; exports file is no longer created (avoiding placeholder exports shadowing config literals)
# to use exports-style overrides, manually run cp config/exports.example ~/.agentstore/exports (it takes precedence over config.yaml)

cat << EOF

=== installation complete ===

Next steps:
  1. Edit credentials:  vi ${STATE}/config.yaml   # fill in bucket AK/SK under storage.s3; fill in gateway key under llm.config
  2. Prefetch embedder: agentstore embedder prefetch  # fastembed only; skips if cached or using a custom embedder
  3. Config wizard:  agentstore setup --write --port auto  # merge OpenCode config + auto-install service
     (codex users:  agentstore setup --agent codex --write --port auto)
  4. Health check:  agentstore doctor

Tip: the agentstore command is in ~/.local/bin; if it is not on your PATH, add:
  export PATH="\${HOME}/.local/bin:\${PATH}"
EOF
