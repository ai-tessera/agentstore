#!/usr/bin/env bash
# GitHub branch protection as code (reproducible, reviewable; idempotent on re-run)
# Usage: scripts/setup_branch_protection.sh [owner/repo] (defaults to parsing git remote)
# Prerequisite: gh CLI is authenticated (gh auth status)
set -euo pipefail

REPO="${1:-}"
if [[ -z "${REPO}" ]]; then
    REPO=$(git remote get-url origin | sed -E 's#.*github.com[:/](.+)(\.git)?$#\1#')
fi
echo "=== configuring branch protection: ${REPO} (main) ==="

# 1. Merge method: squash merge only (title = commit message, ties into commit convention)
gh api -X PATCH "repos/${REPO}" \
    -F allow_squash_merge=true \
    -F allow_merge_commit=false \
    -F allow_rebase_merge=false \
    -F delete_branch_on_merge=true \
    -q '.allow_squash_merge,.allow_merge_commit,.allow_rebase_merge' && echo "✅ squash merge only"

# 2. main branch protection: requires PR + gate check must pass + no force-push/delete
gh api -X PUT "repos/${REPO}/branches/main/protection" \
    -F 'required_status_checks={"strict":true,"contexts":["gate"]}' \
    -F 'enforce_admins=false' \
    -F 'required_pull_request_reviews={"required_approving_review_count":0}' \
    -F 'restrictions=null' \
    -F 'required_linear_history=false' \
    -F 'allow_force_pushes=false' \
    -F 'allow_deletions=false' \
    -F 'block_creations=false' \
    -F 'required_conversation_resolution=true' \
    -q '.url' && echo "✅ main branch protection enabled (gate must pass + squash only + no force-push)"

cat << 'EOF'

Notes:
- the gate check is provided by the `gate` job in .github/workflows/test.yml (aggregating lint + test-python + test-ts)
- solo-maintainer phase allows self-review merge (required_approving_review_count=0); raise to 1 when the team grows
- verify: gh api repos/${REPO}/branches/main/protection
EOF
