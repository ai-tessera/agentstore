## Summary

<!-- One line: what changed and why (will be squash-merged as the commit description, must follow the convention) -->

**Suggested commit title**: `type(scope): description`
<!-- type ∈ feat|fix|docs|style|refactor|perf|test|build|ci|chore|release; scope required -->

## Checklist (must pass before merge)

- [ ] `make lint` all green (ruff / tsc / prettier(TS+MD) / shellcheck)
- [ ] `make test` all green (pytest + bun test)
- [ ] New/changed functionality covered by tests (unit or integration)
- [ ] Docs updated as needed: manual/notes/CHANGELOG (user-visible changes must update CHANGELOG)
- [ ] Version bumped when applicable (release PRs; `scripts/check_version.sh` consistent across all 7 spots)

## Test evidence

<!-- Paste key lines from test output (e.g. "481 passed", "41 pass") -->
