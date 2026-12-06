#!/usr/bin/env bash
# LongMemEval benchmark orchestration: shim (memory adapter + LLM proxy) → harness ingest/retrieval/answering/scoring
#
# Unlike LoCoMo, ingestion is done by the harness itself (sequential per question, pair-level
# checkpoints) — so this script is the ONLY step after the bench instance is up.
#
# Prerequisites:
#   1. Benchmark instance already running (isolated prefix, e.g. port 9528)
#   2. LLM upstream: ~/.agentstore/config.yaml by default (override: LLM_UPSTREAM_BASE/LLM_UPSTREAM_KEY, ANSWERER_MODEL/JUDGE_MODEL)
#
# Usage:
#   ./scripts/benchmark/run_longmemeval.sh <run_id> [extra harness args...]
# Examples:
#   ./scripts/benchmark/run_longmemeval.sh lme-smoke --dataset-path datasets/longmemeval/smoke6.json --all-questions
#   nohup ./scripts/benchmark/run_longmemeval.sh lme-p3b --per-type 8 > results/longmemeval/p3b.log 2>&1 &
set -euo pipefail
cd "$(dirname "$0")/../.."

RUN_ID="${1:?Usage: run_longmemeval.sh <run_id> [extra harness args...]}"
shift
BENCH_URL="${AGENTSTORE_BENCH_URL:-http://127.0.0.1:9528}"
SHIM_PORT="${SHIM_PORT:-9600}"
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT_DIR="${REPO_ROOT}/results/longmemeval/${RUN_ID}"
BENCH_DIR="${REPO_ROOT}/repos/memory-benchmarks"
mkdir -p "${OUT_DIR}"

# 1. Start shim (memory adapter + LLM proxy)
# LLM upstream: defaults read from ~/.agentstore/config.yaml (production model/key;
# Default route below; override via env when needed.
AGENTSTORE_BENCH_URL="${BENCH_URL}" \
LLM_UPSTREAM_BASE="${LLM_UPSTREAM_BASE:-$("${REPO_ROOT}/.venv/bin/python3" -c "import yaml;print(yaml.safe_load(open('$HOME/.agentstore/config.yaml'))['llm']['config']['openai_base_url'])")}" \
LLM_UPSTREAM_KEY="${LLM_UPSTREAM_KEY:-$("${REPO_ROOT}/.venv/bin/python3" -c "import yaml;print(yaml.safe_load(open('$HOME/.agentstore/config.yaml'))['llm']['config']['api_key'])")}" \
uvicorn scripts.benchmark.shim_server:app --port "${SHIM_PORT}" --log-level warning &
SHIM_PID=$!
trap 'kill ${SHIM_PID} 2>/dev/null || true' EXIT
sleep 3
curl -sf "http://127.0.0.1:${SHIM_PORT}/health" > /dev/null

# 2. Harness: per-question ingest + retrieval + answering + judging (pair-level checkpoints, resumable)
cd "${BENCH_DIR}"
OPENAI_BASE_URL="http://127.0.0.1:${SHIM_PORT}/v1" \
OPENAI_API_KEY="via-shim" \
"${REPO_ROOT}/.venv/bin/python" -m benchmarks.longmemeval.run \
  --project-name "${RUN_ID}" \
  --backend oss --mem0-host "http://127.0.0.1:${SHIM_PORT}" \
  --answerer-model "${ANSWERER_MODEL:-kimi-k3}" --judge-model "${JUDGE_MODEL:-kimi-k3}" \
  --output-dir "${OUT_DIR}" \
  --resume \
  "$@"
echo "=== Result dir: ${OUT_DIR} ==="
