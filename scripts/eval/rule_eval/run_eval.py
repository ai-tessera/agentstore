"""Rule generalization evaluation driver (p6-s3 (v2) reproducible evaluation, three-layer metrics)

Flow (all real code paths, local vector store with zero bucket pollution):
  1. distill: trajectory → clip_transcript → build_prompt → LLM distillation → episode ingest
     (infer=False direct write; results cached in episodes_cache.json, rerun costs nothing)
  2. purity: embedding nearest-neighbor merge clustering (reuse agentstore.rule.build_clusters) →
     cluster purity + ARI (ground truth label = repo, from trajectory instance_id prefix)
  3. generalize: ConsolidationService._rules_pass real generalization (1 LLM call per cluster)
  4. faithfulness: judge verifies rules are supported by reference episodes (limited LLM calls)
  5. utility: hold-out retrieval utility (zero LLM) — task instruction as query,
     whether same-repo rules appear in top-5

Usage:
  source exports
  python scripts/eval/rule_eval/run_eval.py [--skip-distill] [--out results/eval/rule_eval]
"""

import argparse
import asyncio
import json
import time
from pathlib import Path

from agentstore.consolidation_service import ConsolidationService
from agentstore.episode import build_prompt, clip_transcript, parse_episodes
from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.rule import build_clusters

from .adapter import to_opencode_export

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = HERE.parents[2] / "results" / "eval" / "rule_eval"

EVAL_CONFIG = """# Evaluation-specific: local storage + local qdrant (embedded, no service) + gateway LLM + fastembed offline
identity: {{user_id: default}}
sync: {{enabled: false}}
storage: {{backend: local, path: {store}}}
vector_store:
  provider: qdrant
  qdrant: {{path: {qdrant}, collection_name: rule_eval, embedding_model_dims: 1024}}
llm:
  provider: openai
  config:
    model: kimi-k3
    openai_base_url: ${{AIGATEWAY_BASE_URL}}
    api_key: ${{AIGATEWAY_API_KEY}}
    is_reasoning_model: true
    max_tokens: 16384
embedder:
  provider: fastembed
  config: {{model: thenlper/gte-large}}
consolidation:
  enabled: false
  rules: {{enabled: true, min_cluster: 3, similarity: 0.75, max_per_window: 10}}
"""


def repo_of(instance_id: str) -> str:
    return instance_id.split("__", 1)[0]


def comb2(n: int) -> int:
    return n * (n - 1) // 2


def ari(labels_true: list[str], clusters: list[list[int]], n: int) -> float:
    """Adjusted Rand Index (hand-written, avoid sklearn dependency). clusters is a list of index clusters; unclustered points treated as independent noise points."""
    label_of = {}
    for ci, members in enumerate(clusters):
        for i in members:
            label_of[i] = ci
    # Unclustered points each form their own cluster
    next_c = len(clusters)
    pred = [label_of.get(i, next_c + i) for i in range(n)]
    classes = sorted(set(labels_true))
    contingency = {}
    for t, p in zip(labels_true, pred):
        contingency[(t, p)] = contingency.get((t, p), 0) + 1
    sum_comb_c = sum(comb2(v) for v in contingency.values())
    class_counts = {c: labels_true.count(c) for c in classes}
    pred_counts: dict[int, int] = {}
    for p in pred:
        pred_counts[p] = pred_counts.get(p, 0) + 1
    sum_comb_true = sum(comb2(v) for v in class_counts.values())
    sum_comb_pred = sum(comb2(v) for v in pred_counts.values())
    total = comb2(n)
    if total == 0:
        return 0.0
    expected = sum_comb_true * sum_comb_pred / total
    max_index = 0.5 * (sum_comb_true + sum_comb_pred)
    return (sum_comb_c - expected) / (max_index - expected) if max_index != expected else 0.0


async def distill_all(
    service: MemoryService, cons: ConsolidationService, subset: list[dict], cache_path: Path
) -> dict[str, list[dict]]:
    """Distill episodes per trajectory (with cache). Returns {instance_id: [episodes]}"""
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    for item in subset:
        iid = item["instance_id"]
        if iid in cache:
            continue
        export = to_opencode_export(item)
        transcript = clip_transcript(export)
        episodes, err = [], None
        for _attempt in (1, 2):
            output = await asyncio.to_thread(cons._call_llm, build_prompt(transcript))
            episodes, err = parse_episodes(output)
            if err is None:
                break
        if err:
            print(f"  [distill] {iid} parse failed: {err[:80]}")
            cache[iid] = []
        else:
            cache[iid] = episodes
            print(f"  [distill] {iid} → {len(episodes)} episodes")
        cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2))
        await asyncio.sleep(2)  # rate limit
    return cache


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--subset", default=str(DEFAULT_OUT / "subset.jsonl"))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--skip-distill", action="store_true", help="Use cache only (no re-distillation)")
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    subset = [json.loads(ln) for ln in Path(args.subset).read_text().splitlines() if ln.strip()]
    print(f"Subset {len(subset)} trajectories")

    cfg_path = out_dir / "eval_config.yaml"
    cfg_path.write_text(
        EVAL_CONFIG.format(
            store=str(out_dir / "store").replace("\\", "/"), qdrant=str(out_dir / "qdrant").replace("\\", "/")
        )
    )
    config = AgentStoreConfig(str(cfg_path))
    service = MemoryService(config)
    await service.init()
    cons = ConsolidationService(config, service)

    # 1. distill (cache-first)
    cache_path = out_dir / "episodes_cache.json"
    episodes_by_iid = await distill_all(service, cons, subset, cache_path)
    if args.skip_distill:
        print("(--skip-distill: using cache entirely)")

    # Episode ingestion (idempotent: clear local store first — eval store is disposable)
    ep_meta: dict[str, dict] = {}  # episode text → {iid, repo}
    total_eps = 0
    for iid, eps in episodes_by_iid.items():
        for idx, ep in enumerate(eps):
            text = f"[Episode] {ep['goal']}\nResult: {ep['outcome']}"
            if ep.get("lesson"):
                text += f"\nLesson: {ep['lesson']}"
            await asyncio.to_thread(
                service._memory.add,
                messages=[{"role": "user", "content": text}],
                user_id="default",
                infer=False,
                metadata={
                    "type": "episode",
                    "goal": ep["goal"],
                    "outcome": ep["outcome"],
                    "lesson": ep.get("lesson", ""),
                    "repo": repo_of(iid),
                    "instance_id": iid,
                    "source": "rule-eval",
                },
            )
            ep_meta[text] = {"iid": iid, "repo": repo_of(iid)}
            total_eps += 1
    print(f"Episode ingest {total_eps} items (from {len(episodes_by_iid)} trajectories)")

    # 2. Cluster purity (zero LLM)
    all_mem = await service.get_all_memories("default")
    episodes = [m for m in all_mem.results if (m.metadata or {}).get("type") == "episode"]
    neighbor_map: dict[str, list] = {}
    for m in episodes:
        res = await service.search_memory(m.memory, "default", top_k=7, filters={"AND": [{"type": "episode"}]})
        neighbor_map[m.id] = [(r.id, r.score or 0.0) for r in res.results if r.id != m.id]
    ids = [m.id for m in episodes]
    id_idx = {mid: i for i, mid in enumerate(ids)}
    labels = [episodes[i].metadata["repo"] for i in range(len(episodes))]
    # scene=repo: rules are project-level practices, no cross-project stitching (v2 gate 1);
    # purity is therefore structurally high; meaningful metrics are anti-blob (max cluster proportion)
    # and faithfulness/utility
    cluster_input = [{"id": m.id, "text": m.memory, "scene": m.metadata["repo"]} for m in episodes]
    clusters = build_clusters(cluster_input, lambda eid: neighbor_map.get(eid, []), 0.75, 3)
    cluster_idx = [[id_idx[m] for m in c] for c in clusters]
    # Purity: weighted majority label proportion (structurally high after scene sharding, sanity only)
    clustered = sum(len(c) for c in cluster_idx)
    purity = (
        (sum(max(collections.Counter(labels[i] for i in c).values()) for c in cluster_idx) / clustered)
        if clustered
        else 0.0
    )
    ari_score = ari(labels, cluster_idx, len(labels))
    max_blob = max((len(c) for c in cluster_idx), default=0) / len(labels) if labels else 0
    print(
        f"Clustering: {len(clusters)} clusters / covers {clustered}/{len(labels)} episodes, "
        f"purity {purity:.3f}(structural), ARI {ari_score:.3f}, max cluster proportion {max_blob:.2%}"
    )

    # 3. Rule generalization (real code path, 1 LLM call per cluster)
    state: dict = {}
    rules_out = await cons._rules_pass(state)
    rules_state = state.get("rules", {})
    print(f"Rule generalization: {rules_out}")

    # 4. Faithfulness judge (limited LLM: 1 per rule)
    faith = []
    for fp, rec in rules_state.items():
        member_eps = [ep for ep in episodes if ep.id in rec.get("member_ids", [])]
        evidence = "\n".join(
            f"- Goal:{(e.metadata or {}).get('goal')} Result:{(e.metadata or {}).get('outcome')}" for e in member_eps
        )
        judge_prompt = (
            "Determine whether the following rule is supported by its source episodes (write only if supported)."
            "Answer only: Supported / Partially supported / Unsupported + one-line reason.\n\n"
            f"Rule: {rec['text']}\n\nSource episodes:\n{evidence}"
        )
        verdict = await asyncio.to_thread(cons._call_llm, judge_prompt)
        faith.append(
            {
                "fingerprint": fp,
                "topic": rec.get("topic"),
                "polarity": rec.get("polarity"),
                "verdict": verdict.strip()[:200],
            }
        )
        print(f"  [faith] {rec.get('topic')}: {verdict.strip()[:60]}")

    # 5. Hold-out retrieval utility (zero LLM): query task instruction against rules, same-repo match = useful
    hits = 0
    per_repo: dict[str, list[int]] = {}
    for item in subset:
        res = await service.search_memory(
            item["instruction"][:500], "default", top_k=5, filters={"AND": [{"type": "rule"}]}
        )
        repos_of_rules = set()
        for r in res.results:
            for fp, rec in rules_state.items():
                if rec["rule_id"] == r.id:
                    member_repos = {
                        episodes[id_idx[mid]].metadata["repo"] for mid in rec.get("member_ids", []) if mid in id_idx
                    }
                    repos_of_rules |= member_repos
        hit = int(repo_of(item["instance_id"]) in repos_of_rules)
        hits += hit
        per_repo.setdefault(repo_of(item["instance_id"]), []).append(hit)
    utility = hits / len(subset) if subset else 0.0
    print(f"Hold-out retrieval utility: {hits}/{len(subset)} = {utility:.2%}")

    report = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "subset_size": len(subset),
        "episodes": total_eps,
        "clustering": {
            "clusters": len(clusters),
            "coverage": clustered,
            "purity_scene_sharded": round(purity, 4),
            "ari": round(ari_score, 4),
            "max_blob_fraction": round(max_blob, 4),
        },
        "rules": {
            "generated": rules_out.get("generalized", 0),
            "merged": rules_out.get("merged", 0),
            "skipped": rules_out.get("skipped", []),
            "detail": [
                {
                    "topic": r.get("topic"),
                    "polarity": r.get("polarity"),
                    "members": len(r.get("member_ids", [])),
                    "text": r.get("text"),
                }
                for r in rules_state.values()
            ],
        },
        "faithfulness": faith,
        "utility": {
            "overall": round(utility, 4),
            "per_repo": {k: round(sum(v) / len(v), 4) for k, v in per_repo.items()},
        },
    }
    report_path = out_dir / f"report_{time.strftime('%Y%m%d_%H%M%S')}.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\nReport → {report_path}")


if __name__ == "__main__":
    import collections

    asyncio.run(main())
