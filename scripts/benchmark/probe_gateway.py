"""Gateway concurrency probe: N concurrent chat calls, measuring throughput and rate limiting (for determining benchmark ingest concurrency)

Upstream defaults to ~/.agentstore/config.yaml (production model/key; the AIGATEWAY
use the default model below). Override via LLM_UPSTREAM_BASE /
LLM_UPSTREAM_KEY / PROBE_MODEL env vars.
"""

import asyncio
import os
import sys
import time

import httpx
import yaml

_prod = yaml.safe_load(open(os.path.expanduser("~/.agentstore/config.yaml")))["llm"]["config"]
BASE = os.environ.get("LLM_UPSTREAM_BASE", _prod["openai_base_url"]).rstrip("/")
KEY = os.environ.get("LLM_UPSTREAM_KEY", _prod["api_key"])
MODEL = os.environ.get("PROBE_MODEL", "kimi-k3")  # match bench answerer/refiner default
N = int(sys.argv[1]) if len(sys.argv) > 1 else 20


async def one(i: int):
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=180) as c:
            r = await c.post(
                f"{BASE}/chat/completions",
                headers={"Authorization": f"Bearer {KEY}"},
                json={
                    "model": MODEL,
                    "messages": [{"role": "user", "content": f"Answer in one sentence: what is {i}+1?"}],
                },
            )
            return time.time() - t0, r.status_code
    except Exception as e:
        return time.time() - t0, str(e)[:60]


async def main():
    t0 = time.time()
    res = await asyncio.gather(*(one(i) for i in range(N)))
    total = time.time() - t0
    ok = [d for d, s in res if s == 200]
    bad = [(d, s) for d, s in res if s != 200]
    print(f"{N} concurrent: total {total:.1f}s | success {len(ok)} | failure {len(bad)}")
    if ok:
        ok.sort()
        print(f"Single call p50={ok[len(ok) // 2]:.1f}s p95={ok[int(len(ok) * 0.95)]:.1f}s max={ok[-1]:.1f}s")
    for d, s in bad[:3]:
        print("  Failure sample:", s)


asyncio.run(main())
