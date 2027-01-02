# AgentStore Reproducible Evaluation Suite (Open-Source Regression/Evaluation)

Quantitative evaluation on public datasets for the three-layer memory system. Anyone can clone
the repo and independently reproduce the numbers (datasets are public, workflows are scripted,
configuration is declared in reports). Positioned as: internal Go/No-Go gating and regression
evidence, not intended for paper-level horizontal comparison.

```
scripts/eval/
├── rule_eval/       # Rule generalization evaluation (SWE-bench public trajectories)
│   ├── fetch_subset.py   # Stratified sampling (fixed seed=42, deterministic and reproducible)
│   ├── adapter.py        # OpenHands trajectory → OpenCode export form
│   └── run_eval.py       # Driver: distill→cluster purity→generalize→faithfulness judge→retrieval utility
└── knowledge_eval/  # Knowledge recall evaluation (BEIR SciFact, zero-LLM throughout)
    └── run_eval.py       # verbatim import→qrels judgment P@10/Recall@10/MRR@10
```

## Common Prerequisites

```bash
source exports   # AIGATEWAY_* (gateway key)
export HF_HUB_OFFLINE=1
export FASTEMBED_CACHE_PATH=/home/hehe/.cache/agentstore-fastembed
```

Note: **Running multiple embedded qdrant evaluation instances in parallel requires each
to have its own HOME** (mem0's migration lock lives under ~/.agentstore/.mem0/migrations_qdrant):
`export HOME=<eval_directory>/home` (already shown in each evaluation script's README examples).

## Rule Generalization Evaluation (rule_eval)

Dataset download (use mirrors when GitHub/HF is unreachable in mainland China, no VPN needed):

```bash
# OpenHands evaluation outputs (SWE-bench Lite, CodeActAgent+haiku, 182MB)
curl -L -o /tmp/opencode/swe-trajs/output.jsonl \
  https://hf-mirror.com/datasets/OpenHands/openhands-evaluation-outputs/resolve/main/outputs/SWE-bench_Lite-test/CodeActAgent/claude-3-5-haiku-20241022_maxiter_100_N_v2.1-no-hint/output.jsonl
```

Running:

```bash
# 1. Extract subset (4 repos × 5 trajectories = 20, seed=42 deterministic)
python scripts/eval/rule_eval/fetch_subset.py
# 2. Evaluate (distillation uses LLM, ~20 calls; cached episodes_cache.json avoids repeated cost on rerun)
export HOME=/work/agentstore/results/eval/rule_eval/home
python -m scripts.eval.rule_eval.run_eval
# Report: results/eval/rule_eval/report_<ts>.json
```

Metric definitions:

- **Clustering**: cluster count/coverage/ARI (ground truth=repo)/max cluster proportion (anti-blob, prevents chain linking into a blob)
- **Faithfulness**: LLM judge verifies rules are supported by reference episodes (quantifying "write only when supported")
- **Hold-out retrieval utility** (zero LLM): query task instruction against rules; a match counts if any same-repo rule appears in top-5

Baseline (2026-10-27, kimi-k3 + gte-large): 4 clusters/coverage 26/30/ARI 0.817/max cluster 30%;
2 rules both judged "supported"; utility 20/20=100%.

## Knowledge Recall Evaluation (knowledge_eval, zero LLM)

```bash
# Data (BEIR SciFact: corpus 5183 docs + queries 300 + qrels)
python -m scripts.eval.knowledge_eval.run_eval --fetch
# Evaluation (smart subset: all qrels-relevant docs retained + randomly padded to 1500; metrics are self-consistent within subset, not comparable to full set)
export HOME=/work/agentstore/results/eval/knowledge_eval/home
python -m scripts.eval.knowledge_eval.run_eval --smart-subset 1500
```

Metrics: P@10 / Recall@10 / MRR@10 (qrels judgment, zero LLM; embedding via local fastembed).
Baseline (2026-10-27, gte-large, 1500 doc subset/4937 chunks):
P@10=0.0997 (SciFact averages ~1 relevant doc per query, ceiling ~0.1), **Recall@10=0.8853, MRR@10=0.7825**.

## Related

- Semantic memory (session QA): `scripts/benchmark/` (LoCoMo baseline 94-98%)
- CI regression layer: tests/ (synthetic episode sets with known cluster structure, zero-cost fast regression)
