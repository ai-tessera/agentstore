"""Streaming stratified subset extraction from OpenHands evaluation outputs (deterministic, reproducible)

Source: OpenHands/openhands-evaluation-outputs (HF, reachable via hf-mirror in China)
  outputs/SWE-bench_Lite-test/CodeActAgent/claude-3-5-haiku-20241022_maxiter_100_N_v2.1-no-hint/output.jsonl
One instance per line: instance_id (repo__project-N), report.resolved (success/failure ground truth), history (trajectory).

Sampling rules (fixed seed=42, anyone rerunning gets the same subset):
  - Group by repo (the __ prefix of instance_id)
  - Take top 4 repos with ≥8 instances
  - 5 per repo: prefer 3 success + 2 failure (fill remaining by seed-random if insufficient)
Output: subset.jsonl (≤20 items, includes full history)

Usage: python scripts/eval/rule_eval/fetch_subset.py [--input path] [--output path]
"""

import argparse
import collections
import json
import random


def repo_of(instance_id: str) -> str:
    return instance_id.split("__", 1)[0]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="/tmp/opencode/swe-trajs/output.jsonl")
    ap.add_argument("--output", default="results/eval/rule_eval/subset.jsonl")
    ap.add_argument("--repos", type=int, default=4)
    ap.add_argument("--per-repo", type=int, default=5)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    by_repo: dict[str, dict[str, list[dict]]] = collections.defaultdict(lambda: {"resolved": [], "failed": []})
    with open(args.input) as f:
        for line in f:
            d = json.loads(line)
            if not d.get("history"):
                continue
            repo = repo_of(d["instance_id"])
            resolved = bool((d.get("report") or {}).get("resolved"))
            keep = {
                "instance_id": d["instance_id"],
                "resolved": resolved,
                "instruction": d.get("instruction", ""),
                "history": d["history"],
            }
            by_repo[repo]["resolved" if resolved else "failed"].append(keep)

    rng = random.Random(args.seed)
    eligible = sorted(
        (r for r, g in by_repo.items() if len(g["resolved"]) + len(g["failed"]) >= 8),
        key=lambda r: -(len(by_repo[r]["resolved"]) + len(by_repo[r]["failed"])),
    )
    picked_repos = eligible[: args.repos]

    subset = []
    for repo in picked_repos:
        g = by_repo[repo]
        rng.shuffle(g["resolved"])
        rng.shuffle(g["failed"])
        pick = g["resolved"][:3] + g["failed"][:2]
        rest = g["resolved"][3:] + g["failed"][2:]
        rng.shuffle(rest)
        pick += rest[: args.per_repo - len(pick)]
        subset.extend(pick)

    import os

    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    with open(args.output, "w") as f:
        for item in subset:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    n_res = sum(1 for s in subset if s["resolved"])
    print(
        f"Subset: {len(subset)} items (success {n_res} / failure {len(subset) - n_res}), "
        f"repo distribution: {dict(collections.Counter(repo_of(s['instance_id']) for s in subset))}"
    )
    print(f"→ {args.output}")


if __name__ == "__main__":
    main()
