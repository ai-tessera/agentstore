"""LoCoMo concurrent ingest driver (replaces harness's sequential ingest loop)

Semantics aligned with harness ingest:
- 1 add per conversation turn (CHUNK_SIZE=1)
- role mapping: speaker_a → user, speaker_b → assistant
- content format "{speaker}: {text}"
- user_id = locomo_{conv_idx}_{run_id}
- on completion, writes harness-compatible ingest checkpoint (_ingestion_{conv_idx}.json),
  so harness skips ingest and goes directly to retrieval/answering/scoring on formal run

Usage:
    python scripts/benchmark/ingest_parallel.py \
        --dataset repos/memory-benchmarks/datasets/locomo/locomo10.json \
        --target http://127.0.0.1:9528 --run-id p4s1 --concurrency 10 \
        --output-dir results/locomo/p4s1 [--conversations 0,1] [--limit-chunks 50]
"""

import argparse
import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

CHUNK_SIZE = 1


def parse_locomo_date(date_str: str) -> datetime | None:
    """Same semantics as harness parse_locomo_date: '1:56 pm on 8 May, 2023'"""
    for fmt in ("%I:%M %p on %d %B, %Y", "%I:%M %p on %d %b, %Y"):
        try:
            return datetime.strptime(date_str, fmt)
        except (ValueError, TypeError):
            continue
    return None


def locomo_date_to_epoch(date_str: str) -> int | None:
    parsed = parse_locomo_date(date_str)
    return int(parsed.replace(tzinfo=UTC).timestamp()) if parsed else None


def session_to_chunks(turns: list[dict], speaker_a: str, speaker_b: str) -> list[list[dict]]:
    """Same semantics as harness session_to_chunks: 1 turn = 1 chunk, role mapping + speaker prefix"""
    chunks = []
    for i in range(0, len(turns), CHUNK_SIZE):
        messages = []
        for turn in turns[i : i + CHUNK_SIZE]:
            speaker = turn.get("speaker", "")
            text = turn.get("text", "")
            role = "user" if speaker == speaker_a else "assistant"
            messages.append({"role": role, "content": f"{speaker}: {text}"})
        if messages:
            chunks.append(messages)
    return chunks


async def ingest_conversation(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    conv_idx: int,
    conv: dict,
    target: str,
    run_id: str,
    output_dir: Path,
    limit_chunks: int | None,
    stats: dict,
) -> None:
    speaker_a = conv["conversation"]["speaker_a"]
    speaker_b = conv["conversation"]["speaker_b"]
    user_id = f"locomo_{conv_idx}_{run_id}"
    # harness's actual checkpoint dir is output_dir/predicted_<project_name>/ (run.py:735)
    cp_path = output_dir / f"predicted_{run_id}" / f"_ingestion_{conv_idx}.json"
    if cp_path.exists():
        print(f"[conv {conv_idx}] checkpoint exists, skip")
        return

    sorted_sessions = sorted(
        (
            (k, conv["conversation"].get(f"{k}_date_time", ""), conv["conversation"][k])
            for k in conv["conversation"]
            if k.startswith("session_") and not k.endswith("_date_time")
        ),
        key=lambda x: x[1],
    )
    # Each chunk carries the session's observed date epoch (harness ingest semantics: mem0.add(timestamp=session_epoch))
    chunks: list[tuple[list[dict], int | None]] = []
    for session_key, date_str, turns in sorted_sessions:
        epoch = locomo_date_to_epoch(date_str)
        chunks.extend((c, epoch) for c in session_to_chunks(turns, speaker_a, speaker_b))
    if limit_chunks:
        chunks = chunks[:limit_chunks]

    async def add_chunk(item):
        messages, epoch = item
        async with sem:
            for attempt in range(
                6
            ):  # 429/5xx/network error exponential backoff retry (gateway budget jitter self-heals)
                t0 = time.time()
                try:
                    payload = {
                        "messages": messages,
                        "user_id": user_id,
                        "app_id": user_id,
                        "infer": True,
                        # app_id=user_id: server-side identity normalization flattens user_id; benchmark isolates by session via app_id
                    }
                    if epoch is not None:
                        payload["timestamp"] = epoch
                    resp = await client.post(f"{target}/v3/memories/add/", json=payload)
                    dt = time.time() - t0
                    if resp.status_code >= 500:
                        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:80]}")
                    if resp.status_code >= 400:
                        stats["errors"] += 1
                        print(f"[conv {conv_idx}] add failed HTTP {resp.status_code}: {resp.text[:120]}")
                        break
                    stats["latencies"].append(dt)
                    stats["done"] += 1
                    if stats["done"] % 100 == 0:
                        print(
                            f"  Progress: {stats['done']} chunks, add avg "
                            f"{sum(stats['latencies'][-100:]) / min(100, len(stats['latencies'])):.1f}s",
                            flush=True,
                        )
                    return
                except Exception as e:
                    if attempt == 5:
                        stats["errors"] += 1
                        print(f"[conv {conv_idx}] add retries exhausted: {str(e)[:100]}", flush=True)
                        return
                    await asyncio.sleep(2**attempt * 2)

    try:
        await asyncio.gather(*(add_chunk(c) for c in chunks))
    except Exception as e:
        print(f"[conv {conv_idx}] session-level error (won't interrupt remaining sessions): {str(e)[:120]}", flush=True)
    cp_path.parent.mkdir(parents=True, exist_ok=True)
    cp_path.write_text(
        json.dumps(
            {
                "chunk_size": CHUNK_SIZE,
                "user_id": user_id,
                "total_chunks_processed": len(chunks),
                "run_id": run_id,
            }
        )
    )
    print(f"[conv {conv_idx}] done: {len(chunks)} chunks → {user_id}", flush=True)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--target", default="http://127.0.0.1:9528")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--concurrency", type=int, default=10)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--conversations", default=None, help="Comma-separated, e.g. 0,1 (default all 10)")
    ap.add_argument("--limit-chunks", type=int, default=None, help="Max N chunks per session (for smoke test)")
    args = ap.parse_args()

    dataset = json.loads(Path(args.dataset).read_text())
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    indices = [int(x) for x in args.conversations.split(",")] if args.conversations else list(range(len(dataset)))

    stats = {"done": 0, "errors": 0, "latencies": []}
    sem = asyncio.Semaphore(args.concurrency)
    t0 = time.time()
    async with httpx.AsyncClient(timeout=300) as client:
        for idx in indices:
            await ingest_conversation(
                client, sem, idx, dataset[idx], args.target, args.run_id, output_dir, args.limit_chunks, stats
            )
    dt = time.time() - t0
    lats = sorted(stats["latencies"])
    summary = {
        "chunks": stats["done"],
        "errors": stats["errors"],
        "elapsed_s": round(dt, 1),
        "add_p50_s": round(lats[len(lats) // 2], 2) if lats else None,
        "add_p95_s": round(lats[int(len(lats) * 0.95)], 2) if lats else None,
    }
    print("Ingest complete:", json.dumps(summary, ensure_ascii=False))
    (output_dir / "ingest_summary.json").write_text(json.dumps(summary, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
