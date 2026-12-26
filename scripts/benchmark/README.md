# AgentStore Benchmark Reproduction Guide (Phase 4)

> Canonical preparation & reproduction guide (both LoCoMo and LongMemEval):
> `docs/en/developer/benchmark-testing.md`. This README is the quick-reference — read the guide
> before your first run.

## Dataset Download (use a machine with VPN access to pre-download when GitHub/HF is unreachable in mainland China)

```bash
# LoCoMo (~1MB, required)
curl -L -o locomo10.json \
  https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json

# LongMemEval (~100MB level, for phase 2)
curl -L -o longmemeval_s_cleaned.json \
  https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json
```

Placement (under /work/agentstore):

```bash
mv locomo10.json repos/memory-benchmarks/datasets/locomo/locomo10.json
mv longmemeval_s_cleaned.json repos/memory-benchmarks/datasets/longmemeval/longmemeval_s_cleaned.json

# Integrity self-check
python3 -c "import json; d=json.load(open('repos/memory-benchmarks/datasets/locomo/locomo10.json')); print('LoCoMo sessions:', len(d))"
python3 -c "import json; d=json.load(open('repos/memory-benchmarks/datasets/longmemeval/longmemeval_s_cleaned.json')); print('LongMemEval questions:', len(d))"
```

## Environment and Instance

```bash
# 1. Dependencies (Tsinghua mirror)
uv pip install aiohttp aiolimiter --index-url https://pypi.tuna.tsinghua.edu.cn/simple

# 2. Benchmark instance (isolated prefix, don't touch production namespace; independent HOME + independent port)
#    config template at .test/prefix-verify/config.yaml: storage.s3.prefix=benchmark,
#    vector_store s3_uri independent prefix, sync/consolidation disabled
#    Pitfalls (p4s2, 2026-11-13):
#    - storage creds must match the bucket's real home (e.g. a local MinIO bucket), NOT the
#      stale MobileCloud EOS values in ./exports — write literals into the bench config (.test/ is gitignored):
#      the daemon credential chain prefers ~/.agentstore/exports over shell env, so `source ./exports`
#      cannot override S3 endpoint/keys for the service process
#    - use e5-large embedder + max_tokens 8192 (reasoning model); the template predates both fixes
source ./exports
HOME=/work/agentstore/.test/bench-home \
AGENTSTORE_CONFIG=/path/to/bench-config.yaml \
agentstore start --config /path/to/bench-config.yaml --port 9528

# 3. Gateway concurrency probe (to determine ingest concurrency)
python scripts/benchmark/probe_gateway.py 20
```

## Running LoCoMo

**One-click (recommended, regression comparisons)**: instance start (reuse if healthy) → ingest →
retrieval/answer/judge → summary with delta vs the p4s2 baseline:

```bash
nohup ./scripts/benchmark/run_all.sh <run_id> > results/locomo/<run_id>.log 2>&1 &
# smoke: ./scripts/benchmark/run_all.sh smoke2 --conversations 0 --limit-chunks 60 --max-questions 10
```

Idempotent: same run_id resumes both phases; a NEW run_id = clean memory namespace (no bucket wipe
needed). BASELINE_RUN/BENCH_PORT/CONCURRENCY env-overridable.

**Manual step-by-step** (equivalent):

```bash
# 1. Concurrent ingest (writes harness-compatible checkpoint, formal run auto-skips ingest)
python scripts/benchmark/ingest_parallel.py \
  --dataset repos/memory-benchmarks/datasets/locomo/locomo10.json \
  --target http://127.0.0.1:9528 --run-id <run_id> --concurrency 10 \
  --output-dir results/locomo/<run_id>

# 2. Retrieval + answering + judge scoring (shim auto-start/stop)
./scripts/benchmark/run_locomo.sh <run_id>

# Smoke test (1 conversation, 10 questions):
python scripts/benchmark/ingest_parallel.py --dataset ... --target ... --run-id smoke \
  --concurrency 8 --output-dir results/locomo/smoke --conversations 0 --limit-chunks 60
./scripts/benchmark/run_locomo.sh smoke 0 10
```

## Artifacts

- `results/locomo/<run_id>/`: harness unified result JSON + checkpoints
- Cleanup: delete `benchmark/` and `benchmark-vectors/` prefixes in the bucket for a clean slate
