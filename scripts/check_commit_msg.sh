#!/usr/bin/env bash
# Commit message convention check (shared single source of truth for the local
# commit-msg hook and CI)
#
# Rules:
#   Title line  type(scope)!?: description
#     type  ∈ feat|fix|docs|style|refactor|perf|test|build|ci|chore|release
#     scope required, [a-zA-Z0-9._/-]+ (e.g. cli, sync, packaging, 0.0.1)
#     description non-empty, ≤100 chars (any language)
#   Trailer    Signed-off-by optional (not enforced since 2026-11-10 — Apache-2.0 §5
#              already defaults inbound=outbound licensing)
#   Exceptions Merge/Revert commits pass both checks unconditionally
#
# Usage:
#   scripts/check_commit_msg.sh <message-file>          # commit-msg hook (full text)
#   scripts/check_commit_msg.sh --msg "message text"    # CI / manual (full text)
#   scripts/check_commit_msg.sh --title "title"         # title only (PR title case)
# Exit code: 0 = compliant; 1 = non-compliant (stderr prints the reason)
set -euo pipefail

MODE="file"
case "${1:-}" in
    --msg) MODE="full"; INPUT="$2" ;;
    --title) MODE="title"; INPUT="$2" ;;
    *) INPUT="${1:?Usage: check_commit_msg.sh <msg-file|--msg text|--title title>}" ;;
esac

if [[ "${MODE}" == "file" ]]; then
    MSG="$(head -1 "${INPUT}")"
else
    MSG="$(head -1 <<< "${INPUT}")"
fi

# Merge/Revert pass unconditionally
if [[ "${MSG}" =~ ^Merge\  ]] || [[ "${MSG}" =~ ^Revert\  ]]; then
    exit 0
fi

TYPES="feat|fix|docs|style|refactor|perf|test|build|ci|chore|release"

fail() { echo "❌ non-compliant commit message: $1" >&2; echo "   rule: type(scope)!?: description (type∈${TYPES}; scope required; description ≤100 chars)" >&2; echo "   actual: ${MSG}" >&2; exit 1; }

# Required type(scope) structure
[[ "${MSG}" =~ ^(${TYPES})\( ]] || fail "missing type or scope (scope is required)"
# Legal scope characters + non-empty description
[[ "${MSG}" =~ ^(${TYPES})\([a-zA-Z0-9._/-]+\)!?:\ .+ ]] || fail "illegal scope characters or empty description"
# Description length
DESC="${MSG#*: }"
[[ ${#DESC} -le 100 ]] || fail "description too long (${#DESC} > 100 chars)"
# Exact type match (prevents prefix smuggling like featx)
TYPE_PART="${MSG%%\(*}"
[[ ",${TYPES//|/,}," == *",${TYPE_PART},"* ]] || fail "unknown type: ${TYPE_PART}"

# Signed-off-by trailer optional (2026-11-10 decision): Apache-2.0 §5 already
# licenses inbound contributions under the same terms; DCO stays as an optional
# provenance enhancement — no trailer check here; signed commits pass naturally.

echo "✅ commit message compliant"
