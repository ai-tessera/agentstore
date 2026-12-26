# AgentStore Release & Packaging (Maintainer Guide)

> For release maintainers. End-user install and usage: `docs/en/user/manual.md`.

## Distribution Tracks

| Track                              | Artifact                                     | Audience                                               | Requirements               | Build                      |
| ---------------------------------- | -------------------------------------------- | ------------------------------------------------------ | -------------------------- | -------------------------- |
| **Portable runtime** (recommended) | `agentstore-<ver>-<platform>.tar.xz` (~250M) | End users without Python                               | none (plugin deps bundled) | `scripts/build_runtime.sh` |
| pip/wheel                          | `agentstore-<ver>-py3-none-any.whl`          | Devs; `agentstore[fastembed]` for local ONNX embedding | uv + PyPI mirror           | `scripts/build_release.sh` |

Platforms: **linux-x86_64, darwin-arm64** — both built on one Linux host (mac via uv cross-platform resolution of official wheels; `aarch64-apple-darwin` python-build-standalone runtime).

## Standard Release Flow

```bash
# 0. Version consistency (pyproject baseline vs CHANGELOG / architecture.md / api.md×2;
#    code versions are importlib.metadata-driven, guarded against re-hardcoding)
./scripts/check_version.sh

# 1. Portable runtime packages (+ on-host verification)
./scripts/build_runtime.sh --verify

# 2. Wheel track (optional)
./scripts/build_release.sh --smoke

# 3. Tag → CI rebuilds (Linux executes tests; macOS is cross-assembled) and publishes
git tag -a v0.0.2 -m "release: v0.0.2" && git push --tags
```

Options: `--platforms linux-x86_64,darwin-arm64` · `--mirror <pypi mirror>` (default tuna; use `https://pypi.org/simple` overseas/CI) · `--pbs-base <URL>` (CPython runtime download source; default official GitHub) · `--verify` (in-artifact pytest + isolated-HOME full-lifecycle smoke).

Runtime pinned: python-build-standalone `20261026`, CPython 3.11.18, sha256-verified, cached at `dist/.runtime-cache/`. To upgrade: bump `PBS_TAG`, `PBS_PY`, `PBS_BASE_DEFAULT`, and both `PBS_SHA256` hashes at the top of `build_runtime.sh`; clear cache and rebuild with `--verify`.

## Package Layout & Install Semantics

```
agentstore-<ver>-<platform>/
├── runtime/{python,lib}     # CPython + all deps (fastembed code included; model weights NOT included)
├── plugins/opencode/        # OpenCode plugin with bundled production node_modules
├── config/                  # config.yaml.example / exports.example
├── install.sh               # atomic runtime replace + CLI shim + config template (no overwrite)
├── LICENSE / NOTICE / THIRD_PARTY_LICENSES / README.md / VERSION
```

install.sh installs to `~/.agentstore/runtime` (atomic replace; no rollback dir is retained), shim at `~/.local/bin/agentstore`; auto-stops a running service; prints the version change; warns about a wiped user-installed fastembed only when the new package lacks it.

## Verification Matrix (release gate)

| Item                          | Command                     | Pass criteria                                                 |
| ----------------------------- | --------------------------- | ------------------------------------------------------------- |
| In-artifact pytest            | `build_runtime.sh --verify` | full suite matches dev                                        |
| Isolated-HOME lifecycle smoke | same                        | install→start→import→search→stop→re-install→uninstall→cleanup |
| mac assembly check            | unpack & inspect            | Mach-O arm64 python; zero ELF leakage; full layout            |
| E2E                           | `make e2e`                  | 12 assertions (service/knowledge/sync/restore roundtrip)      |
| Real-bucket read regression   | manual                      | mem list/search against production config                     |

mac note: **no CI job executes on macOS** (this org has no macOS ARM runner entitlement); `build-mac` cross-assembles on `ubuntu-latest` and performs no execution verification. macOS cannot be emulated locally (QEMU violates the EULA; no macOS containers; darling is x86_64-only). Shell-level mac compatibility is handled by a portable `_timeout` helper and `lsof`-first port lookup.

## Troubleshooting

| Symptom                         | Cause                      | Fix                                                                                        |
| ------------------------------- | -------------------------- | ------------------------------------------------------------------------------------------ |
| Build stuck downloading runtime | GitHub slow from CN        | `source ~/.proxy` or `--pbs-base <mirror>`; cache is reusable                              |
| sha256 mismatch                 | partial download in cache  | delete `dist/.runtime-cache/<file>`, retry                                                 |
| macOS "unverified developer"    | Gatekeeper quarantine      | `xattr -dr com.apple.quarantine ~/.agentstore/runtime` (install.sh attempts automatically) |
| fastembed model download fails  | HF unreachable from CN     | `env.HF_ENDPOINT: https://hf-mirror.com`, or pre-seed `~/.cache/fastembed`                 |
| `agentstore: command not found` | `~/.local/bin` not in PATH | `export PATH="$HOME/.local/bin:$PATH"`                                                     |

## CI Release Pipeline

`.github/workflows/release.yml` (tag `v*`): `build-linux` (ubuntu: build+verify+upload) + `build-mac` (**ubuntu cross-assembly**: build+upload, no execution verification) + `build-wheel` (+smoke) → `release` job (SHA256SUMS + final version-consistency check + GitHub Release with notes). Branch protection is codified in `scripts/setup_branch_protection.sh` (squash-only + gate required + no force-push).
