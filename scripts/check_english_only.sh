#!/usr/bin/env bash
# English-only source gate -- rejects any non-ASCII character in tracked source files.
# Usage:
#   check_english_only.sh              # strict: fail on any non-ASCII in source files
#   check_english_only.sh --baseline   # anti-regression: fail only on new violations vs .english-only-baseline
#   check_english_only.sh --update     # regenerate baseline from current state
set -euo pipefail
cd "$(dirname "$0")/.."

BASELINE=".english-only-baseline"
MODE="strict"
if [[ "${1:-}" == "--baseline" ]] || [[ "${1:-}" == "--update" ]]; then
  MODE="${1#--}"
fi

# Scope: code + tests + scripts + plugins + config templates + root entry points.
# Exclude: docs, results, vendored assets, CI, work files, repos, build artifacts.
SCOPE=(
  ":(exclude)docs/"
  ":(exclude)docs/zh/user/conf.md"
  ":(exclude)results/"
  ":(exclude).github/"
  ":(exclude)README.md"
  ":(exclude)README_zh.md"
  ":(exclude)repos/"
  ":(exclude)node_modules/"
  ":(exclude).venv/"
  ":(exclude)gitbak/"
  # Vendored/minified static assets (not authored by us)
  ":(exclude)agentstore/static/"
  # Non-English fixtures live only in explicitly named *.zh.ts / *.zh.py files
  ":(exclude,glob)**/*.zh.ts"
  ":(exclude,glob)**/*.zh.py"
)

# English docs are opted back INTO the gate explicitly (docs/ is otherwise excluded).
# docs/zh/user/conf.md is the Chinese translation and is explicitly exempted above.
FILES=$( {
  git ls-files -- "${SCOPE[@]}" 2>/dev/null
  echo "docs/en/user/conf.md"
  echo "docs/en/developer/codex-support.md"
} | sort -u)

if [[ -z "$FILES" ]]; then
  echo "check_english_only: no tracked files in scope"
  exit 0
fi

# ASCII range: bytes 0x00-0x7F. Any byte outside this = non-English character
# (CJK, Latin-1 supplement with accents/umlauts, Cyrillic, Arabic, emoji, etc.)
NONASCII='[^\x00-\x7F]'

if [[ "$MODE" == "update" ]]; then
  echo "Generating $BASELINE ..."
true > "$BASELINE"
  while IFS= read -r f; do
    count=$(grep -cP "$NONASCII" "$f" 2>/dev/null || true)
    if [[ -n "$count" ]] && [[ "$count" -gt 0 ]]; then
      echo "$f $count" >> "$BASELINE"
    fi
  done <<< "$FILES"
  count=$(wc -l < "$BASELINE")
  echo "Baseline: $count file(s) with non-ASCII characters"
  exit 0
fi

# --- find current violations ---
declare -A NEW_COUNTS
while IFS= read -r f; do
  cnt=$(grep -cP "$NONASCII" "$f" 2>/dev/null || true)
  cnt=${cnt:-0}
  if (( cnt > 0 )); then
    NEW_COUNTS["$f"]=$cnt
  fi
done <<< "$FILES"

if [[ "$MODE" == "baseline" ]]; then
  if [[ ! -f "$BASELINE" ]]; then
    echo "No $BASELINE found -- run scripts/check_english_only.sh --update first"
    exit 1
  fi
  VIOLATIONS=()
  while IFS= read -r line; do
    file="${line%% *}"
    old_count="${line##* }"
    old_count=$(( old_count + 0 ))  # normalise to integer
    new_count=$(( ${NEW_COUNTS[$file]:-0} + 0 ))
    if (( new_count > old_count )); then
      echo "[FAIL] $file: non-ASCII lines grew ($old_count -> $new_count)"
      VIOLATIONS+=("$file")
    fi
    unset "NEW_COUNTS[$file]"
  done < "$BASELINE"
  # Check new files with non-ASCII (not in baseline)
  for f in "${!NEW_COUNTS[@]}"; do
    echo "[FAIL] $f: new file with ${NEW_COUNTS[$f]} non-ASCII line(s) (not in baseline)"
    VIOLATIONS+=("$f")
  done
  if [[ ${#VIOLATIONS[@]} -gt 0 ]]; then
    echo ""
    echo "Non-ASCII regression detected. Run scripts/check_english_only.sh --update after translating."
    exit 1
  fi
  echo "[PASS] No non-ASCII regression (baseline: $(wc -l < "$BASELINE") files tracked)"
  exit 0
fi

# strict mode
if [[ ${#NEW_COUNTS[@]} -gt 0 ]]; then
  echo "[FAIL] Non-ASCII characters found in ${#NEW_COUNTS[@]} source file(s):"
  for f in "${!NEW_COUNTS[@]}"; do
    echo "  $f (${NEW_COUNTS[$f]} line(s))"
  done | sort
  echo ""
  echo "Run with --baseline for anti-regression mode."
  exit 1
fi
echo "[PASS] English-only: no non-ASCII characters in any source file"