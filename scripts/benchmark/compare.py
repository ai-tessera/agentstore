#!/usr/bin/env python3
"""Summarize a LoCoMo run's metrics, optionally diffed against a baseline run.

Accepts a run directory (newest locomo_results_*.json wins) or a direct JSON path.

Usage:
    python scripts/benchmark/compare.py results/locomo/p4s3                 # summary only
    python scripts/benchmark/compare.py results/locomo/p4s3 results/locomo/p4s2  # delta vs baseline
"""

import glob
import json
import os
import sys


def load(path: str) -> dict:
    if os.path.isdir(path):
        files = sorted(glob.glob(os.path.join(path, "locomo_results_*.json")))
        if not files:
            sys.exit(f"no locomo_results_*.json under {path}")
        path = files[-1]
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    run = load(sys.argv[1])
    base = load(sys.argv[2]) if len(sys.argv) > 2 else None

    meta = run.get("metadata", {})
    print(
        f"run={meta.get('project_name')} questions={meta.get('total_questions')} "
        f"answerer={meta.get('answerer_model')} judge={meta.get('judge_model')}"
    )
    base_metrics = (base or {}).get("metrics_by_cutoff", {})
    base_name = (base or {}).get("metadata", {}).get("project_name", "baseline")

    for cutoff, mm in run.get("metrics_by_cutoff", {}).items():
        acc = mm["overall"]["accuracy"]
        line = f"  {cutoff:<8} overall {acc:5.1f}%"
        if cutoff in base_metrics:
            delta = acc - base_metrics[cutoff]["overall"]["accuracy"]
            line += f"  (delta {delta:+.1f} vs {base_name})"
        print(line)
        for cat, cm in mm.get("by_category", {}).items():
            cat_acc = cm["accuracy"]
            cat_line = f"    {cat:<14} {cat_acc:5.1f}% (n={cm['total']})"
            base_cat = base_metrics.get(cutoff, {}).get("by_category", {}).get(cat)
            if base_cat:
                cat_line += f"  (delta {cat_acc - base_cat['accuracy']:+.1f})"
            print(cat_line)


if __name__ == "__main__":
    main()
