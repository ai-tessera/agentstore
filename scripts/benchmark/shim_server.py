"""mem0 OSS server form adapter + OpenAI-compatible proxy (AgentStore benchmark)

Dual responsibilities:
1. mem0 OSS endpoint form (POST /memories, POST /search, DELETE /memories)
   → forwards to AgentStore benchmark instance (/v3/memories/add/, /v3/memories/search/, /v1/memories/)
2. POST /v1/chat/completions proxy → strips sampling params (temperature/top_p, etc.) that reasoning model gateways reject
   → forwards to real LLM endpoint (used by answerer/judge)

harness (repos/memory-benchmarks clone) stays as-is; all adaptation is in this file.

Usage:
    AGENTSTORE_BENCH_URL=http://127.0.0.1:9528 \
    LLM_UPSTREAM_BASE=https://your_gateway_or_OpenAI \
    LLM_UPSTREAM_KEY=sk-xxx \
    uvicorn scripts.benchmark.shim_server:app --port 9600
"""

import logging
import os
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

AGENTSTORE_URL = os.getenv("AGENTSTORE_BENCH_URL", "http://127.0.0.1:9528").rstrip("/")
LLM_UPSTREAM_BASE = os.getenv("LLM_UPSTREAM_BASE", "").rstrip("/")
LLM_UPSTREAM_KEY = os.getenv("LLM_UPSTREAM_KEY", "")

# Sampling params rejected by reasoning model gateways (submit → 400)
DROP_SAMPLING_KEYS = {"temperature", "top_p", "presence_penalty", "frequency_penalty"}

app = FastAPI(title="agentstore-benchmark-shim")


# ----------------------------------------------------------------------
# mem0 OSS server form adaptation
# ----------------------------------------------------------------------


@app.post("/memories")
async def add_memories(req: Request):
    """harness OSS add → AgentStore /v3/memories/add/ (infer=True for distillation)

    Multi-tenant mapping: AgentStore identity normalization flattens user_id to canonical ID; benchmark
    isolates by session (locomo_N_<run>) so it uses app_id (stored in metadata, filterable on search).

    session_id: derived from the harness user_id, which is already unique per question
    (longmemeval_<qid>_<run> / locomo_N_<run>). The server-side per-session add lock
    (2026-11-24 race fix) serializes only same-session adds; without a per-question
    session_id every bare add folds into the shared daily aggregate session and all
    concurrent questions fully serialize (plus the incremental delta slicing mixes
    one question's messages into another question's extraction input).
    """
    body = await req.json()
    payload = {
        "messages": body.get("messages", []),
        "user_id": body.get("user_id", "default"),
        "app_id": body.get("user_id", "default"),  # session-level isolation key
        "session_id": body.get("user_id") or "default",  # per-question session (see docstring)
        "infer": True,
    }
    if body.get("timestamp") is not None:
        # Observation date anchor (harness passes session epoch when ingesting historical conversations)
        payload["timestamp"] = body["timestamp"]
    async with httpx.AsyncClient(timeout=300) as client:
        resp = await client.post(f"{AGENTSTORE_URL}/v3/memories/add/", json=payload)
    if resp.status_code >= 400:
        return JSONResponse(resp.json(), status_code=resp.status_code)
    data = resp.json()
    # harness only normalizes {"results": [...]} form, no real content needed
    return {"results": data.get("results", []), "memories_created": data.get("memories_created", 0)}


@app.post("/search")
async def search_memories(req: Request):
    """harness OSS search → AgentStore /v3/memories/search/ (app_id filter isolates sessions)"""
    body = await req.json()
    uid = body.get("user_id", "default")
    payload = {
        "query": body.get("query", ""),
        "user_id": uid,
        "top_k": body.get("limit", body.get("top_k", 10)),
        "filters": {"AND": [{"app_id": uid}]},
    }
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(f"{AGENTSTORE_URL}/v3/memories/search/", json=payload)
    if resp.status_code >= 400:
        return JSONResponse(resp.json(), status_code=resp.status_code)
    results = resp.json().get("results", [])
    # Normalize to harness-expected item shape
    return {
        "results": [
            {
                "id": r.get("id", ""),
                "memory": r.get("memory", ""),
                "score": r.get("score", 0),
                "created_at": r.get("created_at"),
                "updated_at": r.get("updated_at"),
                "metadata": r.get("metadata") or {},
            }
            for r in results
        ]
    }


@app.delete("/memories")
async def delete_memories(user_id: str):
    """harness OSS delete user → AgentStore DELETE /v1/memories/"""
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.delete(f"{AGENTSTORE_URL}/v1/memories/", params={"user_id": user_id})
    return JSONResponse(resp.json(), status_code=resp.status_code)


# ----------------------------------------------------------------------
# OpenAI-compatible proxy (strip sampling params)
# ----------------------------------------------------------------------


@app.post("/v1/chat/completions")
async def chat_completions(req: Request):
    body: dict[str, Any] = await req.json()
    for key in DROP_SAMPLING_KEYS:
        body.pop(key, None)
    headers = {"Authorization": f"Bearer {LLM_UPSTREAM_KEY}"}
    async with httpx.AsyncClient(timeout=600) as client:
        resp = await client.post(f"{LLM_UPSTREAM_BASE}/chat/completions", json=body, headers=headers)
    return JSONResponse(resp.json(), status_code=resp.status_code)


@app.get("/health")
async def health():
    return {"status": "ok", "agentstore": AGENTSTORE_URL, "llm_upstream": bool(LLM_UPSTREAM_BASE)}
