# Contributing to AgentStore

Thanks for your interest in contributing! This document is the single source of truth for development workflow and quality gates.

## Quick Setup

Prerequisites on your PATH: [uv](https://docs.astral.sh/uv/) (Python >=3.11 is auto-provisioned), [bun](https://bun.sh) + node/npx (plugin TS toolchain), shellcheck (script lint).

```bash
uv venv && source .venv/bin/activate
uv pip install -e '.[fastembed]' pytest pytest-asyncio ruff pre-commit
cd plugins/opencode && bun install && cd ../..
make setup  # install git hooks: pre-commit (lint) / commit-msg (format) / pre-push (markdown + tests)
```

## The Two Rules (enforced, not optional)

1. **All tests pass before every change lands**: `make test` (pytest + bun test)
2. **Lint is green before tests**: `make lint` (ruff / tsc / prettier(TS+MD) / shellcheck / version check / english-only)

- **`make check`** runs both (lint → test), matching the CI order. Run it before every commit.
- **Pre-commit hooks enforce this automatically**: three layers installed by the setup above — `pre-commit` (lint on every `git commit`), `commit-msg` (commit format), `pre-push` (markdown format check and tests before `git push`).

CI runs the same gates (`lint → test-python + test-ts → gate`); the `gate` check is required for merge.

## Commit Convention

Format: **`type(scope)!?: description`** — scope is **required**.

- **type**: `feat|fix|docs|style|refactor|perf|test|build|ci|chore|release`
- **scope**: `[a-zA-Z0-9._/-]+` (e.g. `cli`, `sync`, `packaging`, `0.0.1`)
- **description**: one line, ≤100 chars (Chinese or English)
- **Sign-off (optional)**: a `Signed-off-by: Name <email>` trailer is welcome but **not required** — Apache-2.0 §5 already defaults inbound contributions to the project's license (`git commit -s` adds one)
- Exceptions: `Merge`/`Revert` commits are auto-allowed
- Enforced by: pre-commit `commit-msg` hook + CI `commit-lint` job (`scripts/check_commit_msg.sh`)
- We squash-merge: the PR title becomes the commit message, so PR titles must comply

> Provenance: Apache-2.0 §5 makes inbound=outbound by default; optional sign-offs add an attestation trail (like the Linux kernel DCO). They do **not** grant relicensing rights — if we ever dual-license commercially and accept substantial external PRs, we'll add a CLA assistant then.

## Documentation Discipline

### Other rules

- **CHANGELOG.md**: every user-facing change must add an entry under `## [Unreleased]` (Keep a Changelog format)

## Testing Discipline

- Python: `pytest` (unit + `integration` markers; integration = full service stack with embedded backends — no external services needed)
- TypeScript plugin: `bun test` (mock `fetch` + mock OpenCode ctx; never hit the network)
- New features require tests; bug fixes require a regression test
- E2E: `make e2e` before releases

## Pull Requests

1. Fork → branch off `main` → make changes → PR to `main`
2. Fill in `.github/PULL_REQUEST_TEMPLATE.md` (checklist: lint/tests/docs/version)
3. Squash merge only; `main` is protected (gate required, no force-push)
4. PR title = final commit message → must follow commit convention above

## Branch & Release (trunk-based, single branch)

| Rule                | Practice                                                       |
| ------------------- | -------------------------------------------------------------- |
| Single merge branch | `main`. All PRs merge here                                     |
| Merge method        | squash merge (one PR = one commit)                             |
| Version tag         | `git tag v0.0.2`, tag triggers release CI                      |
| Version number      | `major.minor.patch` (semver), bump what you change             |
| Urgent fix          | branch `hotfix-xxx` from `main` → PR back to `main` → tag bump |
| What we don't do    | No release branches, no backport, no cherry-pick               |

- Before release: bump `pyproject.toml` version, move CHANGELOG `[Unreleased]` to new version section, `git tag vX.Y.Z`, `git push --tags`
- Release CI (`.github/workflows/release.yml`) auto-builds ubuntu + macOS dual-platform packages and publishes to GitHub Release

## Reporting Bugs / Requesting Features

Use the issue forms (required fields are enforced by GitHub): bug report needs version/platform/backend/repro steps; feature request needs scenario + expected behavior. Questions and ideas go to Discussions.
