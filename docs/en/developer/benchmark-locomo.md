# LoCoMo Baseline

Method: `benchmark-testing.md` (canonical prep/run guide; one-click `./scripts/benchmark/run_all.sh <run_id>`,
idempotent resume; auto-diff when the baseline run artifacts are present). Harness: `repos/memory-benchmarks` via
`scripts/benchmark/shim_server.py` mem0-OSS adapter. Raw artifacts: `results/locomo/` (gitignored).

## Setup under test (mirrors the production setup)

- AgentStore with isolated bucket prefixes (`benchmark/` + `benchmark-vectors/` on the production
  object storage), sync/consolidation disabled, dedicated bench port
- Embedder `intfloat/multilingual-e5-large` (fastembed, local); LLM `kimi-k3` (reasoning,
  `max_tokens 8192`) as refiner/answerer/judge
- Ingest: 5882 turns, mem0-style inference writes, 16-way concurrency, 5.4 h wall, 42 chunks lost
  (0.7%, gateway 429 retries exhausted), p50 add 45 s
- Answer+judge: 1540 questions, ~13 h wall

## Results (1540 questions, LoCoMo categories 1–4; category 5 adversarial excluded per harness default)

| Retrieval cutoff | Overall accuracy | Note                                        |
| ---------------- | ---------------: | ------------------------------------------- |
| top-10           |        **81.7%** | most production-like recall window          |
| top-20           |        **85.5%** | category breakdown below                    |
| top-50           |            87.2% |                                             |
| top-200          |            89.1% | ceiling check (recall stops being the bind) |

Category breakdown @ top-20: single-hop 86.7% (n=841) · multi-hop 86.2% (n=282) · temporal 85.7%
(n=321) · **open-domain 72.9% (n=96) ← weakest** (world knowledge the conversations never state).

Also validated: resume under real conditions — full machine power-off mid-run, next-day resume skipped
ingest and all answered questions, zero loss.

## Follow-up experiments (pre-registered A/B against this baseline)

| Change under test                                                  | Result @top-20                               | Verdict                                                                                                                            |
| ------------------------------------------------------------------ | -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| answerer prompt patch (4 rules), same memories                     | open-domain 71.9% (−1.0pt)                   | NEGATIVE — bottleneck is memory-side, not the answerer                                                                             |
| soft-signal distillation prompt, full re-ingest (+30% pool)        | open-domain 68.8% (−4.2pt), overall −1.8     | NEGATIVE — retrieval dilution beat signal gain; prompt reverted                                                                    |
| per-entity profile pages injected via a separate retrieval channel | open-domain 72.92% (Δ 0.00pt), overall +0.26 | NEGATIVE — channel sound (no dilution) but content moves nothing; layer stays default-off (`consolidation.profiles.enabled=false`) |

Conclusion chain: open-domain is a memory-side gap; same-pool trait injection dilutes retrieval; a
separated profile channel is mechanically sound but generated profile content does not move the needle
(**closed** — reopening requires fresh pre-registration).

## Caveats

- Comparability: vendor-published LoCoMo numbers (e.g. mem0's ~67% J) use different answerer/judge
  models and prompts — not apples-to-apples. Treat 81.7–89.1% as our internal regression baseline:
  future retrieval/memory changes should re-run this flow and compare against it.
- Cost boundary: benchmark answer/judge LLM calls go shim→gateway directly and are **not** visible in
  `agentstore usage` (only AgentStore-internal LLM calls are tracked).
- 0.7% ingest loss has no resume-retry path (conversation checkpoints mark completion) — acceptable
  for the baseline; add `ingest --retry-failed` if 100% is ever needed.

LongMemEval baseline: `benchmark-longmemeval.md` (48q stratified, top-50 89.6%).
