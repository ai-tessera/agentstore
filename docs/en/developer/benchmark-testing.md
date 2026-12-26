# Benchmark Preparation & Reproduction Guide

Canonical setup/run guide for AgentStore memory benchmarks (LoCoMo + LongMemEval). Goal: anyone can
reproduce a run and compare it against the recorded baselines. The LoCoMo baseline record lives in
`benchmark-locomo.md`; this file is about **making runs repeatable**.

Harness: `repos/memory-benchmarks` (external clone) driving AgentStore through
`scripts/benchmark/shim_server.py` (mem0-OSS API adapter + LLM proxy that strips sampling params our
reasoning-model gateway rejects). All benchmark data lives under isolated bucket prefixes
(`benchmark/`, `benchmark-vectors/`) — production data is never touched.

## 0. Run isolation (read before any experiment)

**`user_id` does NOT isolate benchmark conversations.** The service normalizes every `user_id`
to the canonical identity (`identity.user_id`, default `default`; raw id kept only in
`metadata.origin_user_id`). Isolation comes from `app_id`: the shim maps each harness
`user_id` to `app_id=locomo_{conv}_{run}` (and `longmemeval_{qid}_{run}`), and the ingest/search
paths filter by that `app_id`. Re-ingesting the **same run_id** into the same bucket mixes old
and new extractions and voids the A/B; a new `run_id` is a clean namespace.

Protocol (L0, zero code):

- **Every experiment run gets its own bucket prefixes + port.** Create `.test/prefix-verify/config.yaml`
  (gitignored; start from `agentstore_cli/templates/config.yaml`), set `storage.s3.prefix` and
  `vector_store.lancedb_s3.s3_uri` (e.g. `benchmark-exp2/`, `benchmark-vectors-exp2/`), start a
  dedicated instance (e.g. 9529), and point `run_all.sh` at it:
  `BENCH_CONFIG=.test/prefix-exp2/config.yaml BENCH_PORT=9529 ./scripts/benchmark/run_all.sh exp2`
  (both are env-overridable).
- **Profile-layer arms**: dedicated config template under `.test/` —
  consolidation enabled with `auto: false` and ONLY the profiles pass on (`episodes/rules/tasks`
  disabled, `profiles.enabled: true`), `memory.include_profiles: true`. Run order differs from flat
  arms: full ingest → `curl -X POST :PORT/consolidate/trigger` (persona pages generated) → THEN the
  harness. Pages regenerate only when an entity's supporting-memory fingerprint changes.
- **Per-conversation isolation**: within one run, each conversation has its own `app_id`
  namespace; both arms see identical conditions, so A/B comparisons remain valid. Persona
  profile pages inherit the same `app_id` scope.
- **Never re-ingest into a baseline bucket.** Checkpoints are per run-id AND per bucket: a checkpoint
  written against bucket X must never be reused against bucket Y (delete stale `_ingestion_*.json`
  when in doubt).
- Persona attribution survives per-conversation isolation for LoCoMo (two-person dialogues carry
  names in text). Name-less "User …" facts are correct only for genuine user↔assistant sources
  (LongMemEval, real OpenCode usage).

## 1. One-time preparation

### 1.1 Harness repo & dependencies

```bash
# external harness clone (mem0's benchmark suite; LoCoMo dataset is included in it)
git clone https://github.com/mem0ai/memory-benchmarks.git repos/memory-benchmarks

# harness deps go into the repo venv (tsinghua mirror works in mainland China)
.venv/bin/pip install aiohttp aiolimiter python-dotenv openai anthropic \
  -i https://pypi.tuna.tsinghua.edu.cn/simple
```

### 1.2 Datasets

```bash
# LoCoMo (~1 MB) — shipped inside the harness clone; re-download only if missing
curl -L -o repos/memory-benchmarks/datasets/locomo/locomo10.json \
  https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json

# LongMemEval (500 questions) — or let the harness auto-download on first run
curl -L -o repos/memory-benchmarks/datasets/longmemeval/longmemeval_s_cleaned.json \
  https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json

# LongMemEval smoke dataset (6 truncated questions, deterministic seed 42)
.venv/bin/python3 scripts/benchmark/make_lme_smoke_dataset.py
```

Network note: GitHub/HF may be unreachable without a proxy in mainland China — pre-download on a
machine with VPN access, or `source ~/.proxy` before curl if such a proxy file exists on the host.

### 1.3 Bench instance (isolated, port 9528)

Config: `.test/prefix-verify/config.yaml` (gitignored; create it from `agentstore_cli/templates/config.yaml`). Key points:

- **Literal storage credentials** — the daemon credential chain prefers `~/.agentstore/exports` over
  shell env; a config referencing env vars picks up the WRONG values when daemonized.
- `storage.s3.prefix: benchmark/` and an isolated `vector_store.lancedb_s3.s3_uri` — isolation from production data (the same pair used by `scripts/benchmark/README.md`).
- e5-large embedder (1024-dim), refinement LLM `max_tokens: 8192` — match the production templates.
- `sync.enabled: false`, consolidation disabled — benchmark runs must not consolidate.
- Start (run_all.sh does this automatically, reusing a healthy instance):

```bash
HOME="${PWD}/.test/bench-home" AGENTSTORE_CONFIG="${PWD}/.test/prefix-verify/config.yaml" \
  agentstore start --config .test/prefix-verify/config.yaml --port 9528
```

### 1.4 LLM gateway

Answerer/judge calls flow: harness → shim (`127.0.0.1:9600`) → the LLM upstream. Default model
`kimi-k3`. Override the upstream/model via `LLM_UPSTREAM_BASE` / `LLM_UPSTREAM_KEY` /
`ANSWERER_MODEL` / `JUDGE_MODEL` env vars. The shim exists because reasoning-model gateways
reject sampling params.

## 2. One-click runs

```bash
source ./exports

# LoCoMo: instance → ingest (parallel, checkpointed) → retrieval/answer/judge → diff vs baseline
nohup ./scripts/benchmark/run_all.sh <run_id> > results/locomo/<run_id>.log 2>&1 &
# smoke: ./scripts/benchmark/run_all.sh smoke2 --conversations 0 --limit-chunks 60 --max-questions 10

# LongMemEval: instance must be up; harness self-ingests (sequential per question!)
./scripts/benchmark/run_longmemeval.sh lme-smoke \
  --dataset-path "${PWD}/repos/memory-benchmarks/datasets/longmemeval/smoke6.json" --all-questions

# Compare any run against the baseline
.venv/bin/python3 scripts/benchmark/compare.py results/locomo/<run_id>            # summary only
.venv/bin/python3 scripts/benchmark/compare.py results/locomo/<run_id> results/locomo/p4s2  # delta vs baseline
```

Env overrides: `BASELINE_RUN` (default: the recorded baseline run), `BENCH_PORT` (9528), `CONCURRENCY` (16),
`SHIM_PORT` (9600), `AGENTSTORE_BENCH_URL`.

**A new `run_id` = a clean memory namespace** (`app_id=locomo_<i>_<run_id>` /
`longmemeval_<qid>_<run_id>`) — no bucket wipe needed between experiments.

## 3. Checkpoint & resume semantics

Three layers, all under `results/<benchmark>/<run_id>/`:

1. LoCoMo ingestion checkpoints `predicted_<run_id>/_ingestion_*.json` (conversation level,
   record the `user_id` used) — re-running skips completed units.
2. Per-question JSONs `predicted_<run_id>/conv*_q*.json` — retrieval + answer + judge results;
   re-running skips existing ones.
3. Unified `locomo_results_*.json` — final export (tens of MB, gitignored; baseline numbers are
   recorded in `benchmark-locomo.md`).

Resume after a power-off is just: re-run the same command (validated live: power-off mid-run, zero loss).

**Re-answering a subset with a changed answerer prompt** (no re-ingest):

```bash
mkdir -p results/locomo/<exp>
cp -a results/locomo/<baseline>/predicted_<baseline> results/locomo/<exp>/predicted_<exp>   # cp -a: keep mtimes!
# delete the per-question JSONs of the subset you want re-answered, then:
./scripts/benchmark/run_all.sh <exp>
```

Checkpoints carry the ORIGINAL `user_id` (e.g. `locomo_0_<baseline>`), so the experiment reads the
baseline's memory namespaces — retrieval state is reused, only deleted questions re-run search+answer+judge.

## 4. LongMemEval phased plan

Scale: 500 questions, each with its own session haystack — **246,750 turns total (~42× LoCoMo)**;
harness ingests sequentially per question, so ingest dominates wall-clock.

| Phase     | Scope                                                                                                          | Command                                                                       | Est.                                     |
| --------- | -------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- | ---------------------------------------- |
| 3a smoke  | 6 questions (1/type), truncated to 3 sessions each (~189 turns)                                                | `run_longmemeval.sh lme-smoke --dataset-path .../smoke6.json --all-questions` | ~1 h                                     |
| 3b subset | 48 questions, stratified `--per-type 8` (seed 42) — **DONE** (top-50 89.6%, record `benchmark-longmemeval.md`) | `run_longmemeval.sh <run_id> --per-type 8 --max-workers 5`                    | ~24k turns, ~3 days at `--max-workers 5` |
| 3c full   | `--all-questions` (500)                                                                                        | deferred until refinement is faster/batched                                   | —                                        |

**3b parallelization approach** (for future subset runs): shard questions across K harness processes —
each question already has its own user_id namespace, so shards reuse pair-level checkpoints verbatim;
requires a small question-subset filter patch (the harness only offers `--per-type` stratified
selection). **3c sequencing: deferred** — returns with the mem0 OSS comparison arm and the README
Benchmark Scorecard as the final performance-evaluation batch. perf_bench.py descoped: shared dev VM
latency numbers are neither reproducible nor defensible, and the LLM gateway dominates end-to-end
latency; optional one-off "latency anatomy" (embed / vector-query / merge breakdown, labelled
indicative) if reviewers ask about S3 speed.
