#!/usr/bin/env bash
# AgentStore portable runtime release-package build (python-build-standalone real CPython + pre-installed deps)
#
# Output: dist/agentstore-<version>-<platform>.tar.xz (one per platform) + SHA256SUMS
# Platforms: linux-x86_64 / darwin-arm64 (on a Linux host the mac package is cross-platform assembly with no
# execution verification; on a macOS host --verify runs the full pytest + isolated smoke on the darwin package)
#
# Usage:
#   ./scripts/build_runtime.sh                            # build all platforms
#   ./scripts/build_runtime.sh --platforms linux-x86_64   # build only specified platforms (comma-separated)
#   ./scripts/build_runtime.sh --verify                   # verify the host-platform package after build (pytest + isolated smoke)
#   ./scripts/build_runtime.sh --pbs-base <URL>           # override runtime download source (defaults to official GitHub;
#                                                         #   pass a mirror prefix for mainland builds, default is fine for others)
#   ./scripts/build_runtime.sh --mirror <PyPI mirror>     # defaults to tuna; pass https://pypi.org/simple outside China
#
# Runtime source: astral-sh/python-build-standalone (pinned version + sha256 verified; change the constants below when upgrading)
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"
VERSION=$(grep -m1 '^version' pyproject.toml | sed 's/.*"\(.*\)".*/\1/')

# ---- pinned python-build-standalone version (change sha256 together when upgrading) ----
PBS_TAG="20261026"
PBS_PY="3.11.18"
PBS_BASE_DEFAULT="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}"

# Platform table: <pkg-platform>|<PBS asset name>|<uv --python-platform>
PLATFORMS=(
  "linux-x86_64|cpython-${PBS_PY}+${PBS_TAG}-x86_64-unknown-linux-gnu-install_only_stripped.tar.gz|x86_64-unknown-linux-gnu"
  "darwin-arm64|cpython-${PBS_PY}+${PBS_TAG}-aarch64-apple-darwin-install_only_stripped.tar.gz|aarch64-apple-darwin"
)
declare -A PBS_SHA256=(
  ["linux-x86_64"]="17c4978a36c496dc53c08899ef8dad1ad2734f6325f08d6033a1e66419e0af26"
  ["darwin-arm64"]="f3e1cd83a7f1d70e58b0d69102c18bd6867d2f973068dc5cbfd5822e445c66df"
)

MIRROR="${AGENTSTORE_PYPI_MIRROR:-https://pypi.tuna.tsinghua.edu.cn/simple}"
PBS_BASE="${PBS_BASE_DEFAULT}"
ONLY_PLATFORMS=""
VERIFY=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --platforms) ONLY_PLATFORMS="$2"; shift 2;;
    --pbs-base) PBS_BASE="$2"; shift 2;;
    --mirror) MIRROR="$2"; shift 2;;
    --verify) VERIFY=1; shift;;
    *) echo "unknown argument: $1" >&2; exit 2;;
  esac
done

want_platform() {
  [[ -z "${ONLY_PLATFORMS}" ]] && return 0
  [[ ",${ONLY_PLATFORMS}," == *",$1,"* ]]
}

# Host platform detection (--verify only runs on the host platform's package): linux-x86_64 / darwin-arm64
case "$(uname -s)" in
  Linux) HOST_OS=linux;;
  Darwin) HOST_OS=darwin;;
  *) echo "ERROR: unsupported host OS: $(uname -s)" >&2; exit 1;;
esac
HOST_PLAT="${HOST_OS}-$(uname -m)"

# sha256sum is GNU coreutils; macOS ships shasum instead (same "<hash>  <file>" output format)
if command -v sha256sum >/dev/null 2>&1; then
  SHA256SUM=(sha256sum)
else
  SHA256SUM=(shasum -a 256)
fi
echo "=== building portable runtime v${VERSION} (platforms: ${ONLY_PLATFORMS:-all}) ==="
echo "    PyPI mirror: ${MIRROR}"
echo "    runtime source: ${PBS_BASE}"

# 1. Build wheel
echo "--- uv build ---"
uv build --out-dir dist -q
WHEEL="${ROOT}/dist/agentstore-${VERSION}-py3-none-any.whl"
[[ -f "${WHEEL}" ]] || { echo "❌ wheel not produced: ${WHEEL}" >&2; exit 1; }

CACHE="${ROOT}/dist/.runtime-cache"
mkdir -p "${CACHE}"

fetch_runtime() {
  # $1=platform key $2=asset name
  local dst="${CACHE}/$2"
  if [[ ! -f "${dst}" ]]; then
    echo "--- downloading runtime $2 ---"
    curl -fSL --retry 3 --connect-timeout 30 -o "${dst}.part" "${PBS_BASE}/$2"
    mv "${dst}.part" "${dst}"
  fi
  echo "${PBS_SHA256[$1]}  ${dst}" | "${SHA256SUM[@]}" -c - >/dev/null || { echo "❌ sha256 verification failed: $2" >&2; exit 1; }
  echo "    sha256 ✓"
}

HOST_STAGE=""
for entry in "${PLATFORMS[@]}"; do
  IFS='|' read -r PLAT ASSET UVPLAT <<< "${entry}"
  want_platform "${PLAT}" || continue
  PKG="agentstore-${VERSION}-${PLAT}"
  STAGE="${ROOT}/dist/.stage-${PKG}"
  echo "=== [${PLAT}] ${PKG} ==="

  fetch_runtime "${PLAT}" "${ASSET}"

  rm -rf "${STAGE}"
  mkdir -p "${STAGE}/${PKG}/runtime"

  # 2. Extract runtime (archive top-level dir is python/)
  tar -xzf "${CACHE}/${ASSET}" -C "${STAGE}/${PKG}/runtime/"
  [[ -x "${STAGE}/${PKG}/runtime/python/bin/python3" ]] || { echo "❌ unexpected runtime layout" >&2; exit 1; }

  # 3. Pre-install deps (cross-platform resolution, wheels only; the portable package is a full track — includes fastembed/onnxruntime for alternative embedding,
  #    while the pip track stays lean with fastembed as an optional extra)
  echo "--- uv pip install (${UVPLAT}, incl. fastembed) ---"
  uv pip install \
    --target "${STAGE}/${PKG}/runtime/lib" \
    --python-platform "${UVPLAT}" \
    --python-version "3.11" \
    --only-binary ":all:" \
    --index-url "${MIRROR}" \
    "${WHEEL}[fastembed]" \
    modelscope

  # Post-install guard: mem0's lemmatize_for_bm25 (memory_service.py:1246) lazily imports
  # spaCy for BM25 token normalization and degrades gracefully to raw text when spacy is
  # absent. AgentStore has no functional dependency on spacy or en_core_web_sm; including
  # them adds ~80 MB (spacy ~20 MB + en_core_web_sm model ~12 MB + transitive deps) with
  # zero gain. Warn if a transitive dep pulled them in so the maintainer can investigate
  # (e.g. future mem0ai version adding spacy as a core dep or [nlp] extra).
  if [ -d "${STAGE}/${PKG}/runtime/lib/spacy" ]; then
    echo "⚠️  spacy detected in runtime deps (source: likely a transitive dep update)"
    echo "   agentstore does not use spacy; BM25 lemmatization degrades gracefully without it"
    echo "   consider pinning or adding a constraint to exclude spacy from the runtime bundle"
  fi

  # 4. Clean up bytecode caches
  find "${STAGE}/${PKG}/runtime" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
  find "${STAGE}/${PKG}/runtime" -name '*.pyc' -delete 2>/dev/null || true

  # 5. Assemble (plugin / config templates / install script / readme)
  mkdir -p "${STAGE}/${PKG}/plugins"
  cp -r plugins/opencode "${STAGE}/${PKG}/plugins/"
  # pland #36 decision ⑤: ship PRODUCTION node_modules so the installer needs no bun/npm at
  # install time. Dev deps (typescript/prettier/bun-types ≈44MB) pruned; the dev tree is
  # never touched. Without bun on the build host, ship without deps (installer falls back).
  rm -rf "${STAGE}/${PKG}/plugins/opencode/node_modules"
  # package-lock.json is lockfileVersion 1 — bun 1.4+ aborts trying to migrate it
  # ("unsupported lockfileVersion 1"), which also breaks install.sh's bun branch at
  # install time. The dist resolves fresh via bun; the npm fallback needs no lockfile.
  rm -f "${STAGE}/${PKG}/plugins/opencode/package-lock.json"
  if command -v bun >/dev/null 2>&1; then
    # Same native-dep quirk as install.sh: bun may exit non-zero on gyp errors for irrelevant
    # optional packages (e.g. better-sqlite3 header downloads) while the JS deps are actually
    # complete — judge by @opencode-ai presence, not the exit code (verified 2026-11-03)
    (cd "${STAGE}/${PKG}/plugins/opencode" && bun install --production --no-progress >/dev/null 2>&1) || true
    if [[ ! -d "${STAGE}/${PKG}/plugins/opencode/node_modules/@opencode-ai" ]]; then
      echo "⚠️ bun production install failed — plugin ships without node_modules (installer falls back to bun/npm)"
    fi
  else
    echo "⚠️ bun not found on build host — plugin ships without node_modules (installer falls back to bun/npm)"
  fi

  # 5.0.1 node_modules diet (approved 2026-11-22): strip development-only artifacts from the
  # bundled plugin deps. KEEP: LICENSE* (redistribution compliance), package.json, dist/,
  # *.map (production debugging — user decision). Conservative rules:
  #   - type-only packages (e.g. @cloudflare/workers-types): DIRECT package dirs only (parent is
  #     node_modules or an @scope dir — nested subpath-export stubs like compromise/one excluded),
  #     zero .js files, and no main/exports/bin/module entry that could be runtime-required
  #   - pure-TS src/ dirs: only inside real package dirs (package.json present), only when no
  #     .js exists inside (runtime resolves dist/; a src with .js may be the package entry)
  #   - docs/tests/examples/benchmark/.github dirs, README/CHANGELOG/HISTORY files
  NM="${STAGE}/${PKG}/plugins/opencode/node_modules"
  if [[ -d "${NM}" ]]; then
    NM_BEFORE=$(du -sm "${NM}" | cut -f1)
    find "${NM}" -mindepth 1 -maxdepth 2 -type d | while read -r d; do
      parent="$(basename "$(dirname "${d}")")"
      [[ "$(dirname "${d}")" == "${NM}" || "${parent}" == @* ]] || continue
      [[ -f "${d}/package.json" ]] || continue
      find "${d}" -name '*.js' -print -quit | grep -q . && continue
      grep -Eq '"(main|exports|bin|module)"\s*:' "${d}/package.json" && continue
      rm -rf "${d}"
    done
    find "${NM}" -mindepth 1 -maxdepth 1 -type d -name '@*' -empty -delete
    find "${NM}" -mindepth 2 -maxdepth 3 -type d -name src | while read -r d; do
      [[ -f "$(dirname "${d}")/package.json" ]] || continue
      find "${d}" -name '*.js' -print -quit | grep -q . || rm -rf "${d}"
    done
    find "${NM}" -type d \( -name test -o -name tests -o -name example -o -name examples -o -name docs -o -name benchmark -o -name .github \) -prune -exec rm -rf {} +
    find "${NM}" -type f \( -iname 'readme*' -o -iname 'changelog*' -o -iname 'history*' \) -delete
    echo "node_modules diet: ${NM_BEFORE}MB → $(du -sm "${NM}" | cut -f1)MB"
  fi
  mkdir -p "${STAGE}/${PKG}/config"
  cp agentstore_cli/templates/config.yaml "${STAGE}/${PKG}/config/config.yaml.example"
  cp agentstore_cli/templates/exports "${STAGE}/${PKG}/config/exports.example"
  cp scripts/install_runtime.sh "${STAGE}/${PKG}/install.sh"
  chmod +x "${STAGE}/${PKG}/install.sh"
  echo "${VERSION}" > "${STAGE}/${PKG}/VERSION"

  # 5.1 Third-party license manifest (Apache-2.0 §4(d) compliance: redistribution must include third-party LICENSE texts)
  echo "--- generating THIRD_PARTY_LICENSES ---"
  cp LICENSE NOTICE "${STAGE}/${PKG}/"
  if ! command -v pip-licenses >/dev/null 2>&1; then
    uv tool install pip-licenses --index-url "${MIRROR}" -q 2>/dev/null || true
  fi
  if command -v pip-licenses >/dev/null 2>&1; then
    # dist-info metadata is platform-agnostic: linux/mac packages share a single scan result
    PYTHONPATH="${STAGE}/${PKG}/runtime/lib" pip-licenses --format=plain \
      > "${STAGE}/${PKG}/THIRD_PARTY_LICENSES" 2>/dev/null \
      || echo "⚠️ pip-licenses generation failed (non-blocking)"
  else
    echo "⚠️ pip-licenses unavailable, skipping THIRD_PARTY_LICENSES (non-blocking)"
  fi

  cat > "${STAGE}/${PKG}/README.md" << 'ENDOFREADME'
# AgentStore portable runtime (${PLAT}, zero Python dependencies)

    tar -xf agentstore-*-${PLAT}.tar.xz && cd agentstore-*-${PLAT}
    ./install.sh                      # install runtime + CLI shim + plugins + config templates
    # macOS: if prompted "cannot verify developer": xattr -dr com.apple.quarantine ~/.agentstore/runtime
    # edit ~/.agentstore/config.yaml to fill in bucket AK/SK and LLM gateway key, then:
    agentstore setup --write && agentstore start && agentstore doctor

Tip: the agentstore command lives in ~/.local/bin; if not on PATH:
    export PATH="\${HOME}/.local/bin:\${PATH}"
Note: fastembed local ONNX embedding code is bundled; first use downloads model weights
(~2.3 GB) into ~/.cache/agentstore-fastembed. When huggingface.co is unreachable the same
model is fetched automatically from ModelScope (the modelscope client is bundled);
alternatively set `HF_ENDPOINT: https://hf-mirror.com` in the `env` section of
config.yaml, or reuse an existing model cache (User Manual).
ENDOFREADME
#




  # 6. Package as .tar.xz (approved 2026-11-22: xz-only, no dual gz; -T2 keeps compression RAM
  # ~1.4GB so low-memory build hosts stay safe; keep stage if host-platform verification requested)
  tar -cf - -C "${STAGE}" "${PKG}" | xz -9e -T2 -c > "${ROOT}/dist/${PKG}.tar.xz"
  if [[ "${VERIFY}" == "1" && "${PLAT}" == "${HOST_PLAT}" ]]; then
    HOST_STAGE="${STAGE}"
  else
    rm -rf "${STAGE}"
  fi
  ls -lh "${ROOT}/dist/${PKG}.tar.xz"
done

( cd dist && "${SHA256SUM[@]}" agentstore-${VERSION}-*.tar.xz > SHA256SUMS )
echo "=== build complete ==="

# 7. Verify (host-executable platform only): in-package pytest full run + isolated HOME smoke
if [[ "${VERIFY}" == "1" ]]; then
  if [[ -z "${HOST_STAGE}" ]]; then
    echo "⚠️ host platform ${HOST_PLAT} has no matching output, skipping verification"
    exit 0
  fi
  PKG="agentstore-${VERSION}-${HOST_PLAT}"
  RT_PYTHON="${HOST_STAGE}/${PKG}/runtime/python/bin/python3"
  RT_LIB="${HOST_STAGE}/${PKG}/runtime/lib"
  OVERLAY="${ROOT}/dist/.verify-overlay"

  echo "=== Verification 1/2: in-package pytest full run ==="
  # overlay: test framework only (fastembed already in main lib), not in release package; install once, reusable
  if [[ ! -d "${OVERLAY}" ]]; then
    uv pip install --python "${RT_PYTHON}" --target "${OVERLAY}" \
      --index-url "${MIRROR}" pytest pytest-asyncio
  fi
  ( cd /tmp && PYTHONPATH="${RT_LIB}:${OVERLAY}" "${RT_PYTHON}" -m pytest "${ROOT}/tests" -q )

  echo "=== Verification 2/2: isolated HOME smoke ==="
  SMOKE_HOME=$(mktemp -d)
  REAL_HOME="${HOME}"
  trap 'rm -rf ${SMOKE_HOME} ${HOST_STAGE}' EXIT
  tar -xf "${ROOT}/dist/${PKG}.tar.xz" -C "${SMOKE_HOME}"
  export HOME="${SMOKE_HOME}"
  "${SMOKE_HOME}/${PKG}/install.sh"
  export PATH="${SMOKE_HOME}/.local/bin:${PATH}"
  agentstore --help >/dev/null

  # self-contained smoke config: local storage + embedded qdrant + fastembed (injected via overlay; all data dirs inside SMOKE_HOME)
  export PYTHONPATH="${OVERLAY}${PYTHONPATH:+:$PYTHONPATH}"
  export HF_HUB_OFFLINE=1
  export FASTEMBED_CACHE_PATH="${REAL_HOME}/.cache/agentstore-fastembed"
  # NOTE: unquoted heredoc — ${SMOKE_HOME} must expand to real paths; a quoted
  # heredoc writes literal "${SMOKE_HOME}/data" which the service then creates
  # as a literal directory under the CWD (repo root litter, 2026-11-23).
  cat > "${SMOKE_HOME}/.agentstore/config.yaml" << EOF
storage:
  backend: local
  path: ${SMOKE_HOME}/data
vector_store:
  provider: qdrant
  qdrant:
    path: ${SMOKE_HOME}/qdrant
    collection_name: smoke
    embedding_model_dims: 1024
llm:
  provider: openai
  config:
    model: smoke-placeholder
    openai_base_url: http://127.0.0.1:9
    api_key: smoke-placeholder
embedder:
  provider: fastembed
  config:
    model: intfloat/multilingual-e5-large
EOF

  echo "portable runtime smoke test" > "${SMOKE_HOME}/smoke-doc.md"

  agentstore start --port 9531
  sleep 2
  agentstore status --port 9531
  agentstore import docs "${SMOKE_HOME}/smoke-doc.md" --write
  agentstore mem search "portable runtime" --top-k 3
  agentstore stop

  # Upgrade path: reinstall same package (idempotent + version comparison output) + version command
  "${SMOKE_HOME}/${PKG}/install.sh" | grep -E "installation complete" 
  agentstore version
  # Uninstall path: preview without writing files → execute (--purge full purge, temp HOME has no real credentials)
  agentstore uninstall > "${SMOKE_HOME}/uninstall_preview.txt"
  grep -q "uninstall execution plan" "${SMOKE_HOME}/uninstall_preview.txt" || {
    echo "ERROR: uninstall preview missing expected content"; exit 1;
  }
  agentstore uninstall --write --purge
  [[ ! -e "${SMOKE_HOME}/.local/bin/agentstore" ]] && echo "uninstall cleanup confirmed (shim removed)"
  unset HOME; export HOME="${REAL_HOME}"
  echo "=== verification passed ==="
fi
