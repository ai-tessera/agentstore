#!/usr/bin/env bash
# One-click LoCoMo run: bench instance → ingest (checkpoint-resume) → retrieval/answer/judge → summary diff
#
# Idempotent: re-running with the same run_id resumes both phases (conversation checkpoints +
# per-question JSONs). A NEW run_id = clean namespace (app_id=locomo_<i>_<run_id>) without wiping
# bucket prefixes — use a new run_id per experiment to compare against the p4s2 baseline.
#
# Usage:
#   ./scripts/benchmark/run_all.sh <run_id> [--conversations 0,1] [--limit-chunks N] [--max-questions N]
# Examples:
#   nohup ./scripts/benchmark/run_all.sh p4s3 > results/locomo/p4s3.log 2>&1 &   # full run
#   ./scripts/benchmark/run_all.sh smoke2 --conversations 0 --limit-chunks 60 --max-questions 10
set -euo pipefail
cd "$(dirname "$0")/../.."

RUN_ID="${1:?Usage: run_all.sh <run_id> [--conversations 0,1] [--limit-chunks N] [--max-questions N]}"
shift
CONVS=""
LIMIT=""
MAXQ=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --conversations) CONVS="$2"; shift 2 ;;
    --limit-chunks) LIMIT="$2"; shift 2 ;;
    --max-questions) MAXQ="$2"; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

BENCH_HOME="${BENCH_HOME:-${PWD}/.test/bench-home}"
BENCH_CONFIG="${BENCH_CONFIG:-${PWD}/.test/prefix-verify/config.yaml}"
BENCH_PORT="${BENCH_PORT:-9528}"
BASELINE_RUN="${BASELINE_RUN:-p4s2}"
if [[ -f ./exports ]]; then
  # shellcheck disable=SC1091
  source ./exports
fi

# 1. Bench instance (reuse a healthy one; otherwise start)
if curl -sf "http://127.0.0.1:${BENCH_PORT}/health" > /dev/null 2>&1; then
  echo "== bench instance healthy on ${BENCH_PORT}, reusing"
else
  echo "== starting bench instance on ${BENCH_PORT} (isolated benchmark/ prefixes)"
  HOME="${BENCH_HOME}" AGENTSTORE_CONFIG="${BENCH_CONFIG}" \
    agentstore start --config "${BENCH_CONFIG}" --port "${BENCH_PORT}"
  sleep 4
  curl -sf "http://127.0.0.1:${BENCH_PORT}/health" > /dev/null
fi

# 2. Ingest (per-conversation checkpoints: resumed/skipped automatically)
.venv/bin/python3 scripts/benchmark/ingest_parallel.py \
  --dataset repos/memory-benchmarks/datasets/locomo/locomo10.json \
  --target "http://127.0.0.1:${BENCH_PORT}" \
  --run-id "${RUN_ID}" \
  --concurrency "${CONCURRENCY:-16}" \
  --output-dir "results/locomo/${RUN_ID}" \
  ${CONVS:+--conversations "${CONVS}"} ${LIMIT:+--limit-chunks "${LIMIT}"}

# 3. Retrieval + answering + judging (per-question checkpoints: resumed automatically)
./scripts/benchmark/run_locomo.sh "${RUN_ID}" "${CONVS:-0,1,2,3,4,5,6,7,8,9}" "${MAXQ}"

# 4. Summary (+ delta vs baseline run when present)
if [[ "${RUN_ID}" != "${BASELINE_RUN}" && -d "results/locomo/${BASELINE_RUN}" ]]; then
  .venv/bin/python3 scripts/benchmark/compare.py "results/locomo/${RUN_ID}" "results/locomo/${BASELINE_RUN}"
else
  .venv/bin/python3 scripts/benchmark/compare.py "results/locomo/${RUN_ID}"
fi
