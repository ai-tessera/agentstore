# AgentStore unified dev entry (langgraph style: `make test` runs the full stack)

.PHONY: setup test lint format verify check

SHELLCHECK := $(shell command -v shellcheck 2>/dev/null || echo $(HOME)/.local/bin/shellcheck)

# One-time contributor bootstrap: install git hooks (pre-commit lint / commit-msg format / pre-push markdown + tests)
# so the same gates as CI fire locally on every commit/push
setup:
	.venv/bin/pre-commit install
	.venv/bin/pre-commit install -t commit-msg
	.venv/bin/pre-commit install -t pre-push

# Full-stack unit tests: Python (pytest) + TS plugin (bun test) — must be green on every change
test:
	.venv/bin/python -m pytest tests -q
	cd plugins/opencode && bun test

PRETTIER := plugins/opencode/node_modules/.bin/prettier

# All-language static checks: ruff + tsc + prettier(TS/MD) + shellcheck + version consistency + english-only
# (check_version.sh was CI-only — a no-push release left the CHANGELOG mismatch invisible for
# days; run it locally so version drift fails before commit, not after push)
lint:
	.venv/bin/ruff check .
	.venv/bin/ruff format --check .
	cd plugins/opencode && npx tsc --noEmit && npx prettier --check "*.ts" "core/*.ts"
	$(PRETTIER) --check "**/*.md"
	$(SHELLCHECK) -S warning scripts/*.sh
	scripts/check_version.sh
	scripts/check_english_only.sh --baseline

# Daily gate: lint → test (must run before committing; same order as CI)
check: lint test

# One-shot formatting
format:
	.venv/bin/ruff check . --fix
	.venv/bin/ruff format .
	cd plugins/opencode && npx prettier --write "*.ts" "core/*.ts"
	$(PRETTIER) --write "**/*.md"

# End-to-end (isolated-env full chain: service/knowledge/sync/restore)
e2e:
	bash tests/e2e/run_e2e.sh

# Pre-release full verification: unit tests + dual-platform package build & smoke
verify: test
	./scripts/build_runtime.sh --verify
