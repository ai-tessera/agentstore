#!/usr/bin/env bash
# LoCoMo benchmark orchestration: shim (memory adapter + LLM proxy) → harness retrieval/answering/scoring
#
# Prerequisites:
#   1. Benchmark instance already running (isolated prefix, e.g. port 9528)
#   2. Ingestion already completed (scripts/benchmark/ingest_parallel.py wrote ingestion checkpoints)
#   3. LLM upstream: ~/.agentstore/config.yaml by default (override: LLM_UPSTREAM_BASE/LLM_UPSTREAM_KEY, ANSWERER_MODEL/JUDGE_MODEL)
#
# Usage: ./scripts/benchmark/run_locomo.sh <run_id> [conversations] [max_questions]
set -euo pipefail
cd "$(dirname "$0")/../.."

RUN_ID="${1:?Usage: run_locomo.sh <run_id> [conversations] [max_questions]}"
CONVERSATIONS="${2:-0,1,2,3,4,5,6,7,8,9}"
MAX_Q="${3:-}"
BENCH_URL="${AGENTSTORE_BENCH_URL:-http://127.0.0.1:9528}"
SHIM_PORT="${SHIM_PORT:-9600}"
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
OUT_DIR="${REPO_ROOT}/results/locomo/${RUN_ID}"
DATASET="${REPO_ROOT}/repos/memory-benchmarks/datasets/locomo/locomo10.json"
BENCH_DIR="${REPO_ROOT}/repos/memory-benchmarks"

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

# 2. harness: retrieval + answering + scoring (ingestion already done by ingest_parallel.py and skipped via checkpoint)
cd "${BENCH_DIR}"
OPENAI_BASE_URL="http://127.0.0.1:${SHIM_PORT}/v1" \
OPENAI_API_KEY="via-shim" \
python -m benchmarks.locomo.run \
  --project-name "${RUN_ID}" \
  --backend oss --mem0-host "http://127.0.0.1:${SHIM_PORT}" \
  --answerer-model "${ANSWERER_MODEL:-kimi-k3}" --judge-model "${JUDGE_MODEL:-kimi-k3}" \
  --conversations "${CONVERSATIONS}" \
  --dataset-path "${DATASET}" \
  --output-dir "${OUT_DIR}" \
  ${MAX_Q:+--max-questions "${MAX_Q}"} \
  --resume
echo "=== Result dir: ${OUT_DIR} ==="
