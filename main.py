#!/usr/bin/env python3
"""AgentStore minimal end-to-end Demo

================================================================================
How it works
================================================================================

An interactive command-line Demo that validates the complete AgentStore user story:

  User enters conversation
    → Mem0 refines memory (calls remote Ollama qwen3 for refinement + qwen3-embedding for vectors)
    → LanceDB on S3 stores vectors (regular bucket)
    → Original sessions written to regular bucket (recall/ prefix)
    → New conversation first retrieves historical memories (from LanceDB on S3)
    → Shows recalled memories

【Architecture】
  User terminal
    ↓ input conversation
  main.py (local)
    ├─ Mem0 (pip library)
    │    ├─ LLM refinement → Ollama qwen3 (localhost)
    │    ├─ Embedding → Ollama qwen3-embedding:4b (localhost)
    │    └─ Vector storage → LanceDBS3 provider → cloud object storage bucket
    └─ Original sessions → boto3 S3 → cloud object storage bucket (recall/ prefix)

【Usage】
    source /work/agentstore/exports
    source /work/agentstore/.venv/bin/activate
    python main.py

    # Specify user ID (different users have isolated memories)
    python main.py --user-id alice

    # Use local Mock mode (no cloud writes, pure local test)
    python main.py --local

【Commands】
    /search <query>   Manual memory search
    /list             List all memories
    /quit             Exit
================================================================================
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import boto3

from agentstore.mem0_env import configure_mem0_environment

configure_mem0_environment()

from mem0 import Memory  # noqa: E402

from agentstore.vector_stores.lancedb_s3 import register_lancedb_s3  # noqa: E402

# ==============================================================================
# Configuration
# ==============================================================================

OLLAMA_BASE_URL = "http://localhost:11434"
S3_ENDPOINT = os.getenv("S3_ENDPOINT", "http://eos.jinan.cmecloud.cn")
S3_BUCKET = os.getenv("S3_BUCKET", "agentstore-demo")
VECTOR_DIMS = 2560  # qwen3-embedding:4b


def build_mem0_config(s3_uri: str):
    """Build Mem0 config: remote Ollama + LanceDB on S3"""
    return {
        "llm": {
            "provider": "ollama",
            "config": {
                "model": "qwen3:latest",
                "ollama_base_url": OLLAMA_BASE_URL,
                "temperature": 0.1,
                "max_tokens": 8192,  # reasoning models burn reasoning_tokens against max_tokens; 2000 empties output
            },
        },
        "embedder": {
            "provider": "ollama",
            "config": {
                "model": "qwen3-embedding:4b",
                "ollama_base_url": OLLAMA_BASE_URL,
            },
        },
        "vector_store": {
            "provider": "lancedb_s3",
            "config": {
                "s3_uri": s3_uri,
                "collection_name": "memories",
                "embedding_model_dims": VECTOR_DIMS,
                "distance_metric": "cosine",
                "endpoint_url": S3_ENDPOINT,
                "region_name": os.getenv("VECTOR_REGION", "jinan1"),
                "access_key": os.getenv("VECTOR_ACCESS_KEY"),
                "secret_key": os.getenv("VECTOR_SECRET_KEY"),
            },
        },
        "version": "v1.1",
    }


def build_mem0_config_local():
    """Local Mock mode: Mem0 + local Qdrant, no cloud writes"""
    return {
        "llm": {
            "provider": "ollama",
            "config": {
                "model": "qwen3:latest",
                "ollama_base_url": OLLAMA_BASE_URL,
                "temperature": 0.1,
                "max_tokens": 8192,  # reasoning models burn reasoning_tokens against max_tokens; 2000 empties output
            },
        },
        "embedder": {
            "provider": "ollama",
            "config": {
                "model": "qwen3-embedding:4b",
                "ollama_base_url": OLLAMA_BASE_URL,
            },
        },
        "vector_store": {
            "provider": "qdrant",
            "config": {
                "collection_name": "mem0",
                "embedding_model_dims": VECTOR_DIMS,
                "path": "/tmp/qdrant",
            },
        },
        "version": "v1.1",
    }


def create_s3_client():
    """Create regular bucket S3 client (for storing original sessions)"""
    return boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        region_name=os.getenv("VECTOR_REGION", "jinan1"),
        aws_access_key_id=os.getenv("VECTOR_ACCESS_KEY"),
        aws_secret_access_key=os.getenv("VECTOR_SECRET_KEY"),
    )


def ensure_bucket(s3, bucket: str):
    """Ensure S3 bucket exists"""
    try:
        s3.head_bucket(Bucket=bucket)
    except Exception:
        s3.create_bucket(Bucket=bucket)
        print(f"  Created bucket {bucket}")


def save_session_to_s3(s3, bucket: str, user_id: str, session_id: str, role: str, content: str):
    """Write a conversation message to the regular bucket"""
    key = f"recall/{user_id}/{session_id}/{int(time.time() * 1000)}.json"
    body = json.dumps(
        {
            "role": role,
            "content": content,
            "timestamp": time.time(),
        },
        ensure_ascii=False,
    )
    s3.put_object(Bucket=bucket, Key=key, Body=body.encode("utf-8"))
    return key


# ==============================================================================
# Main flow
# ==============================================================================


def main():
    parser = argparse.ArgumentParser(description="AgentStore minimal end-to-end Demo")
    parser.add_argument("--user-id", default="demo_user", help="User ID")
    parser.add_argument("--local", action="store_true", help="Local Mock mode (no cloud writes)")
    args = parser.parse_args()

    session_id = f"session-{int(time.time())}"

    print("=" * 60)
    print("AgentStore Demo")
    print("=" * 60)
    print(f"User:   {args.user_id}")
    print(f"Session: {session_id}")
    print(f"Mode:   {'Local Mock (no cloud)' if args.local else 'Cloud (cloud object storage)'}")
    print(f"LLM:    qwen3:latest @ {OLLAMA_BASE_URL}")
    print(f"Embed:  qwen3-embedding:4b @ {OLLAMA_BASE_URL}")
    if not args.local:
        print(f"S3:     {S3_ENDPOINT} / {S3_BUCKET}")
    print()
    print("Enter conversation to start. Commands: /search <query> search memories, /list list all, /quit exit")
    print()

    # Initialize
    s3 = None
    if args.local:
        config = build_mem0_config_local()
        print("[Init] Local Mock mode (Qdrant local vector store)")
    else:
        register_lancedb_s3()
        s3_uri = f"s3://{S3_BUCKET}/vectors/"
        config = build_mem0_config(s3_uri)
        print(f"[Init] Cloud mode (LanceDB on S3: {s3_uri})")

        # Ensure regular bucket exists (stores original sessions + vector files)
        s3 = create_s3_client()
        ensure_bucket(s3, S3_BUCKET)

    init_start = time.time()
    memory = Memory.from_config(config)
    print(f"[Init] Mem0 ready, took {time.time() - init_start:.2f}s")
    print()

    # Conversation loop
    while True:
        try:
            user_input = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nGoodbye!")
            break

        if not user_input:
            continue

        if user_input == "/quit":
            print("Goodbye!")
            break

        if user_input == "/list":
            all_memories = memory.get_all(filters={"user_id": args.user_id})
            memories = all_memories.get("results", [])
            print(f"\n{len(memories)} memories total:")
            for m in memories:
                print(f"  - [{m.get('id', '')[:8]}] {m.get('memory')}")
            print()
            continue

        if user_input.startswith("/search "):
            query = user_input[8:].strip()
            if not query:
                print("Usage: /search <query>")
                continue
            search_start = time.time()
            results = memory.search(query=query, filters={"user_id": args.user_id})
            search_elapsed = time.time() - search_start
            memories = results.get("results", [])
            print(f"\nFound {len(memories)} memories (took {search_elapsed:.2f}s):")
            for r in memories:
                print(f"  - {r.get('memory')} (score={r.get('score', 0):.4f})")
            print()
            continue

        # Normal conversation flow
        # 1. Search related memories
        search_start = time.time()
        results = memory.search(query=user_input, filters={"user_id": args.user_id})
        recalled = results.get("results", [])
        search_elapsed = time.time() - search_start

        if recalled:
            print(f"\n  [Recalled {len(recalled)} memories, {search_elapsed:.2f}s]")
            for r in recalled:
                print(f"    - {r.get('memory')}")

        # 2. Simulate Agent reply (simplified in Demo, actual Agent's LLM generates it)
        print(f"\nAgent: I remember: {user_input}")
        if recalled:
            print(f"  (I recalled {len(recalled)} related memories)")

        # 3. Write memories (Mem0 refinement → embedding → LanceDB on S3 / local Qdrant)
        add_start = time.time()
        result = memory.add(
            messages=[
                {"role": "user", "content": user_input},
                {"role": "assistant", "content": f"I remember: {user_input}"},
            ],
            user_id=args.user_id,
            metadata={"session_id": session_id, "source": "agentstore-demo"},
        )
        add_elapsed = time.time() - add_start
        new_memories = result.get("results", [])
        if new_memories:
            print(f"  [Refined {len(new_memories)} new memories, {add_elapsed:.2f}s]")
            for m in new_memories:
                print(f"    + {m.get('memory')}")
        else:
            print(f"  [No new memories (duplicate or no refinement needed), {add_elapsed:.2f}s]")

        # 4. Save original session to regular bucket (cloud mode)
        if s3 and not args.local:
            try:
                save_session_to_s3(s3, S3_BUCKET, args.user_id, session_id, "user", user_input)
            except Exception as e:
                print(f"  [Session save failed: {e}]")

        print()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"\n❌ Startup failed: {type(e).__name__}: {e}")
        import traceback

        traceback.print_exc()
        sys.exit(1)
