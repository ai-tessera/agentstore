# LongMemEval 48q Baseline

Method: `benchmark-testing.md`; harness: `repos/memory-benchmarks` via `scripts/benchmark/shim_server.py`
mem0-OSS adapter. Raw artifacts: `results/longmemeval/` (gitignored).

## Setup under test

- Repo `.venv` bench instance, dedicated bench port, isolated prefixes `benchmark/` +
  `benchmark-vectors/` on the production object storage
- Embedder `intfloat/multilingual-e5-large` (fastembed, local); LLM `kimi-k3` (reasoning,
  `max_tokens 8192`) for extraction/answer/judge
- `--max-workers 5`; per-question isolation `longmemeval_<qid>_<run_id>`; chunk-level checkpoints
  (`chunk_size=2`); 48-question stratified subset, 6 types × 8, seed 42

## Results (12,006 pairs ingested, zero loss)

| Retrieval cutoff | Overall accuracy | Note                          |
| ---------------- | ---------------: | ----------------------------- |
| top-10           |            77.1% |                               |
| top-20           |            85.4% |                               |
| top-50           |        **89.6%** | retrieval sweet spot          |
| top-200          |            85.4% | over-wide windows admit noise |

Category breakdown @ top-50: single-session-assistant **100%** · single-session-preference **100%** ·
temporal-reasoning **100%** · single-session-user 87.5% · knowledge-update 87.5% ·
**multi-session 62.5% ← weakest** (cross-session synthesis; mirrors LoCoMo's open-domain gap).

Data integrity: 48/48 questions, `sum(total_pairs_failed)` = **0** (12,006/12,006); empty-answer audit
@ top-10: 0/48. One storm-damaged question was reset and re-ingested before scoring (moved the official
top-50 from 91.7% to the honest 89.6%).

## What is covered (and what is not)

The benchmark grades the **write path + retrieval path** end to end: REST add → per-session locked write
pipeline → **level-1 distillation (session messages → mem0-extracted fact memories with `refs` to raw
sessions)** → fastembed local embeddings → `lancedb_s3` persistence → hybrid search at four cutoffs.
Every QA memory pool was produced by this pipeline, so the scores directly measure it.

**Not covered: consolidation** — the second-level "sessions → episodes/tasks/rules" derived-memory layer
is never exercised by this harness, and the benchmark has no scoring dimension for episode/rule quality.
**Claims about the episode/rule layer require separate validation; they are not implied by these
numbers.** Also out of scope: daily-aggregate session path, memory lifecycle ops, MCP channel.

## Caveats

- 48-question stratified subset (small-N, ±13 pt at 95% CI) with all-LLM roles on `kimi-k3` — treat as
  our internal regression baseline; vendor-published numbers are not apples-to-apples.
