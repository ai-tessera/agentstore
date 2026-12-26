#!/usr/bin/env bash
# AgentStore release package one-shot build
# Output: dist/agentstore-<version>-linux-x86_64.tar.gz + SHA256SUMS
# Usage: ./scripts/build_release.sh [--smoke]
set -euo pipefail

cd "$(dirname "$0")/.."
VERSION=$(grep -m1 '^version' pyproject.toml | sed 's/.*"\(.*\)".*/\1/')
PLATFORM="linux-$(uname -m)"
PKG="agentstore-${VERSION}-${PLATFORM}"
STAGE="dist/${PKG}"
MIRROR="https://pypi.tuna.tsinghua.edu.cn/simple"

echo "=== building agentstore v${VERSION} (${PLATFORM}) ==="

# 1. Clean + build wheel
rm -rf dist "${STAGE}"
mkdir -p "${STAGE}"
echo "--- uv build ---"
uv build --out-dir dist -q
WHEEL=$(ls dist/agentstore-${VERSION}-py3-none-any.whl)
echo "wheel: ${WHEEL}"

# 2. Assemble release directory
cp "${WHEEL}" "${STAGE}/"
mkdir -p "${STAGE}/plugins"
cp -r plugins/opencode "${STAGE}/plugins/"
# plugin ships without node_modules (source package; users don't need deps)
rm -rf "${STAGE}/plugins/opencode/node_modules"
mkdir -p "${STAGE}/config"
cp agentstore_cli/templates/config.yaml "${STAGE}/config/config.yaml.example"
cp agentstore_cli/templates/exports "${STAGE}/config/exports.example"
cp scripts/install.sh "${STAGE}/install.sh"
chmod +x "${STAGE}/install.sh"

# 3. README (3-line quickstart)
cat > "${STAGE}/README.md" << 'EOF'
# AgentStore quickstart

    tar -xf agentstore-*.tar.gz && cd agentstore-*
    ./install.sh                      # install CLI + plugin + config templates
    # edit ~/.agentstore/exports to fill in bucket AK/SK, then:
    agentstore setup --write && agentstore start && agentstore doctor

See docs/en/user/manual.md (user manual, available in the repo).
EOF

# 4. Package + checksum
tar -czf "dist/${PKG}.tar.gz" -C dist "${PKG}"
( cd dist && sha256sum "${PKG}.tar.gz" > SHA256SUMS )
echo "=== output ==="
ls -lh "dist/${PKG}.tar.gz"

# 5. Smoke test (optional)
if [[ "${1:-}" == "--smoke" ]]; then
    echo "=== smoke test (temporary HOME) ==="
    SMOKE_HOME=$(mktemp -d)
    REAL_HOME="${HOME}"
    trap 'rm -rf ${SMOKE_HOME}' EXIT
    tar -xzf "dist/${PKG}.tar.gz" -C "${SMOKE_HOME}"
    export HOME="${SMOKE_HOME}"
    # fastembed offline cache: HOME is now a temp dir; point back to the real durable cache (same strategy as tests/conftest.py)
    export HF_HUB_OFFLINE="${HF_HUB_OFFLINE:-1}"
    export FASTEMBED_CACHE_PATH="${FASTEMBED_CACHE_PATH:-${REAL_HOME}/.cache/agentstore-fastembed}"
    "${SMOKE_HOME}/${PKG}/install.sh" --mirror "${MIRROR}"
    export PATH="${SMOKE_HOME}/.local/bin:${PATH}"
    agentstore setup --check || true
    # inject local-backend test config (start verification without real bucket credentials)
    cp tests/test_config.yaml "${SMOKE_HOME}/.agentstore/config.yaml"
    agentstore start
    sleep 2
    agentstore status
    agentstore stop
    echo "=== smoke test passed ==="
fi
