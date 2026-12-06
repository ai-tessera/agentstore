"""Knowledge recall evaluation (p6-s3, BEIR SciFact subset, near-zero token)

Data source (reachable via hf-mirror in China):
  BeIR/scifact        corpus + queries (parquet)
  BeIR/scifact-qrels  test.tsv (relevance labels)

Flow (verbatim real import path, zero LLM throughout — embedding via local fastembed):
  1. Download three files (--fetch)
  2. Import each doc via import_knowledge_doc (verbatim chunking into unified collection)
  3. Search per query (type=knowledge filter) → qrels judgment for P@10 / Recall@10 / MRR@10
  4. Output JSON report + console summary

Usage:
  source exports
  python -m scripts.eval.knowledge_eval.run_eval --fetch
  python -m scripts.eval.knowledge_eval.run_eval          # direct eval if already downloaded
"""

import argparse
import asyncio
import json
import time
from pathlib import Path

import pyarrow.parquet as pq

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE.parents[2] / "results" / "eval" / "knowledge_eval"
BASE = "https://hf-mirror.com/datasets/BeIR"
FILES = {
    "corpus.parquet": f"{BASE}/scifact/resolve/main/corpus/corpus-00000-of-00001.parquet",
    "queries.parquet": f"{BASE}/scifact/resolve/main/queries/queries-00000-of-00001.parquet",
    "qrels_test.tsv": f"{BASE}/scifact-qrels/resolve/main/test.tsv",
}

EVAL_CONFIG = """# Evaluation-specific: local storage + local qdrant embedded + fastembed offline (zero LLM throughout)
identity: {{user_id: default}}
sync: {{enabled: false}}
consolidation: {{enabled: false}}
storage: {{backend: local, path: {store}}}
vector_store:
  provider: qdrant
  qdrant: {{path: {qdrant}, collection_name: knowledge_eval, embedding_model_dims: 1024}}
llm:
  provider: openai
  config:
    model: kimi-k3
    openai_base_url: ${{AIGATEWAY_BASE_URL}}
    api_key: ${{AIGATEWAY_API_KEY}}
    is_reasoning_model: true
    max_tokens: 2000
embedder:
  provider: fastembed
  config: {{model: thenlper/gte-large}}
"""


def fetch():
    import urllib.request

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for name, url in FILES.items():
        dest = DATA_DIR / name
        if dest.exists():
            print(f"Already exists, skip: {name}")
            continue
        print(f"Downloading {name} ...")
        urllib.request.urlretrieve(url, dest)
    print("Download complete")


def load_data():
    corpus = pq.read_table(DATA_DIR / "corpus.parquet").to_pylist()
    queries = pq.read_table(DATA_DIR / "queries.parquet").to_pylist()
    qrels: dict[str, dict[str, int]] = {}
    with open(DATA_DIR / "qrels_test.tsv") as f:
        f.readline()  # skip header
        for line in f:
            qid, docid, score = line.rstrip("\n").split("\t")[:3]
            if int(score) > 0:
                qrels.setdefault(str(qid), {})[str(docid)] = int(score)
    return corpus, queries, qrels


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true", help="Download data first")
    ap.add_argument("--limit-docs", type=int, default=None, help="Limit corpus doc count (for smoke test)")
    ap.add_argument(
        "--smart-subset",
        type=int,
        default=None,
        help="Smart subset size: all qrels-relevant docs retained + random padding (metrics self-consistent)",
    )
    args = ap.parse_args()
    if args.fetch:
        fetch()

    corpus, queries, qrels = load_data()
    if args.limit_docs:
        corpus = corpus[: args.limit_docs]
    elif args.smart_subset:
        # Smart subset: all qrels-relevant docs retained + random padding — metrics self-consistent within subset (stated incomparable to full set)
        import random

        relevant_ids = {did for rels in qrels.values() for did in rels}
        by_id = {str(d["_id"]): d for d in corpus}
        keep = set(relevant_ids) & set(by_id)
        rest = [d for d in corpus if str(d["_id"]) not in keep]
        random.Random(42).shuffle(rest)
        corpus = [by_id[i] for i in keep] + rest[: max(0, args.smart_subset - len(keep))]
        print(f"Smart subset: {len(corpus)} docs (includes all {len(keep)} relevant docs)")
    print(f"Corpus {len(corpus)} docs, queries {len(queries)} (labeled {len(qrels)})")

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cfg_path = DATA_DIR / "eval_config.yaml"
    cfg_path.write_text(
        EVAL_CONFIG.format(
            store=str(DATA_DIR / "store").replace("\\", "/"), qdrant=str(DATA_DIR / "qdrant").replace("\\", "/")
        )
    )
    service = MemoryService(AgentStoreConfig(str(cfg_path)))
    await service.init()

    # 1. verbatim import (real knowledge import path; idempotent — rerun auto-skips already-imported chunks)
    t0 = time.time()
    total_chunks = 0
    for i, doc in enumerate(corpus):
        text = f"{doc.get('title', '')}\n\n{doc.get('text', '')}".strip()
        res = await service.import_knowledge_doc(
            source=f"scifact-{doc['_id']}.txt", data=text, user_id="default", infer=False, tags=["scifact"]
        )
        total_chunks += res.get("chunks_new", 0)
        if (i + 1) % 500 == 0:
            print(
                f"  Import progress {i + 1}/{len(corpus)}, cumulative new chunks {total_chunks}, elapsed {time.time() - t0:.0f}s"
            )
    print(f"Import complete: {total_chunks} new chunks, {time.time() - t0:.0f}s")

    # 2. Retrieval evaluation (qrels judgment, zero LLM)
    p10_hits = 0
    mrr_sum = 0.0
    recall_hits = 0
    n_eval = 0
    for q in queries:
        qid = str(q["_id"])
        relevant = qrels.get(qid)
        if not relevant:
            continue
        n_eval += 1
        res = await service.search_memory(q["text"], "default", top_k=10, filters={"AND": [{"type": "knowledge"}]})
        # Hit doc: refs contain scifact-<docid>.txt
        ranked_docids = []
        for r in res.results:
            for ref in (r.metadata or {}).get("refs", []):
                if "scifact-" in ref:
                    did = ref.split("scifact-")[1].split(".txt")[0]
                    ranked_docids.append(did)
                    break
        top = set(ranked_docids[:10])
        hit_docs = top & set(relevant)
        p10_hits += len(hit_docs)
        recall_hits += len(hit_docs) / len(relevant)
        for rank, did in enumerate(ranked_docids[:10], 1):
            if did in relevant:
                mrr_sum += 1.0 / rank
                break
    metrics = {
        "n_queries": n_eval,
        "precision_at_10": round(p10_hits / (10 * n_eval), 4) if n_eval else 0,
        "recall_at_10": round(recall_hits / n_eval, 4) if n_eval else 0,
        "mrr_at_10": round(mrr_sum / n_eval, 4) if n_eval else 0,
        "corpus_docs": len(corpus),
        "chunks_total": total_chunks,
        "elapsed_s": round(time.time() - t0, 1),
    }
    print("\n=== SciFact Knowledge Recall Metrics ===")
    print(json.dumps(metrics, ensure_ascii=False, indent=2))
    report_path = DATA_DIR / f"report_{time.strftime('%Y%m%d_%H%M%S')}.json"
    report_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=2))
    print(f"Report → {report_path}")


if __name__ == "__main__":
    asyncio.run(main())
