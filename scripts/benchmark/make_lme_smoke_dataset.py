#!/usr/bin/env python3
"""Build a truncated LongMemEval smoke dataset (pipeline-valid, NOT score-valid).

Picks one question per question_type (seed-deterministic stratified sampling, mirroring the
harness's sampling) and keeps only the first N haystack sessions of each — enough to verify the
ingest/search/answer/judge pipeline end-to-end in minutes instead of days.

Usage:
    python scripts/benchmark/make_lme_smoke_dataset.py \
        [--input repos/memory-benchmarks/datasets/longmemeval/longmemeval_s_cleaned.json] \
        [--output repos/memory-benchmarks/datasets/longmemeval/smoke6.json] \
        [--sessions 3] [--seed 42]
"""

import argparse
import collections
import json
import random


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", default="repos/memory-benchmarks/datasets/longmemeval/longmemeval_s_cleaned.json")
    ap.add_argument("--output", default="repos/memory-benchmarks/datasets/longmemeval/smoke6.json")
    ap.add_argument("--sessions", type=int, default=3, help="haystack sessions kept per question")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    with open(args.input, encoding="utf-8") as f:
        data = json.load(f)

    by_type: dict[str, list[dict]] = collections.defaultdict(list)
    for q in data:
        by_type[q["question_type"]].append(q)

    rng = random.Random(args.seed)
    smoke = []
    for qtype in sorted(by_type):
        pool = sorted(by_type[qtype], key=lambda q: q["question_id"])
        q = rng.choice(pool)
        q = dict(q)
        q["haystack_sessions"] = q["haystack_sessions"][: args.sessions]
        q["haystack_session_ids"] = q["haystack_session_ids"][: args.sessions]
        q["haystack_dates"] = q["haystack_dates"][: args.sessions]
        turns = sum(len(s) for s in q["haystack_sessions"])
        smoke.append(q)
        print(f"  {qtype:<28} {q['question_id']}  sessions={len(q['haystack_sessions'])} turns={turns}")

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(smoke, f, ensure_ascii=False)
    total = sum(len(s) for q in smoke for s in q["haystack_sessions"])
    print(f"wrote {args.output}: {len(smoke)} questions, {total} turns total")


if __name__ == "__main__":
    main()
