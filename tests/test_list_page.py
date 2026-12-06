"""True pagination (Item 1, 2026-12-04): shared LIKE predicate builder, LanceDBS3
list_page pushdown, MemoryService.list_memories_page fast/fallback paths.

False-green guards required by the plan review: a fake store WITH list_page must prove
the fast path never calls the full-pull get_all; ESCAPE exactness and count/page parity
are pinned against a real local lancedb (not mocks).
"""

import json

import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService, _escape_like_literal, _payload_like_pred
from agentstore.storage.factory import get_file_storage

_CONFIG = """
identity:
  user_id: default
storage:
  backend: local
  path: ./data
vector_store:
  provider: qdrant
  qdrant:
    path: /tmp/qdrant
llm:
  provider: openai
  config:
    model: test-model
    openai_base_url: http://127.0.0.1:9
    api_key: dummy
embedder:
  provider: fastembed
  config:
    model: intfloat/multilingual-e5-large
"""


class _FakeMemory:
    """mem0 Memory stand-in: vector_store attachment + get_all for the fallback path"""

    def __init__(self, records=None):
        self.records = dict(records or {})
        self.vector_store = None
        self.get_all_calls = 0

    def get_all(self, filters=None, top_k=10000):
        self.get_all_calls += 1
        return {
            "results": [
                {"id": rid, "metadata": meta}
                for rid, meta in self.records.items()
                if meta.get("user_id") == (filters or {}).get("user_id")
            ][:top_k]
        }


class _FakeVSPaged:
    """Vector store exposing count_rows + list_page like LanceDBS3 (fast path)"""

    def __init__(self, rows):
        self.rows = list(rows)
        self.count_calls = []
        self.page_calls = []

    def count_rows(self, filter=None):
        self.count_calls.append(filter)
        return len(self.rows)

    def list_page(self, filter_pred, limit, offset):
        self.page_calls.append((filter_pred, limit, offset))
        out = []
        for rid, payload in self.rows[offset : offset + limit]:
            m = type("Row", (), {})()
            m.id = rid
            m.payload = payload
            out.append(m)
        return out


def _svc(tmp_path, monkeypatch, fake):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_CONFIG)
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    monkeypatch.setattr(svc, "_memory", fake)
    storage = get_file_storage(backend="local", storage_path=str(tmp_path / "store"))
    monkeypatch.setattr(svc, "_storage", storage)
    return svc


def _mk_payload(uid, data, ctype="memory"):
    return {"data": data, "user_id": uid, "type": ctype, "hash": "h", "created_at": "2026-01-01T00:00:00Z"}


def test_escape_like_literal():
    assert _escape_like_literal("test_user") == "test\\_user"
    assert _escape_like_literal("100%_") == "100\\%\\_"
    assert _escape_like_literal("back\\slash") == "back\\\\slash"


def test_payload_like_pred_parity():
    """Whole-literal escaping: every wildcard in a fragment (incl. structural '_') is
    escaped to a literal match -- semantic parity is verified against real lancedb below."""
    pred = _payload_like_pred(['"type": "episode"', '"goal": "', '"user_id": "default"'])
    assert pred == (
        "payload_json LIKE '%\"type\": \"episode\"%' ESCAPE '\\' AND "
        "payload_json LIKE '%\"goal\": \"%' ESCAPE '\\' AND "
        "payload_json LIKE '%\"user\\_id\": \"default\"%' ESCAPE '\\'"
    )


def test_payload_like_pred_escapes_wildcards():
    pred = _payload_like_pred(['"user_id": "test_user"'])
    assert "test\\_user" in pred and "ESCAPE '\\'" in pred


@pytest.mark.asyncio
async def test_list_memories_page_fast_path(tmp_path, monkeypatch):
    rows = [("m1", _mk_payload("default", "a")), ("m2", _mk_payload("default", "b", "episode"))]
    fake = _FakeMemory({"m1": {"user_id": "default", "data": "a"}, "m2": {"user_id": "default", "data": "b"}})
    fake.vector_store = _FakeVSPaged(rows)
    svc = _svc(tmp_path, monkeypatch, fake)

    out = await svc.list_memories_page("default", page=1, page_size=1)

    assert out["count"] == 2
    assert len(out["results"]) == 1
    assert fake.vector_store.page_calls[0][1:] == (1, 0)  # limit, offset
    assert fake.get_all_calls == 0  # fast path: full pull never happens (false-green guard)
    item = out["results"][0]
    assert item.memory in ("a", "b")
    # mem0 parity: metadata excludes core keys but keeps custom keys
    assert "data" not in item.metadata and "hash" not in item.metadata and "created_at" not in item.metadata
    assert item.metadata["type"] in ("memory", "episode")


@pytest.mark.asyncio
async def test_list_memories_page_fallback(tmp_path, monkeypatch):
    fake = _FakeMemory(
        {f"m{i}": {"user_id": "default", "data": f"d{i}", "created_at": f"2026-01-0{i}T00:00:00Z"} for i in range(4)}
    )
    fake.vector_store = None
    svc = _svc(tmp_path, monkeypatch, fake)

    out = await svc.list_memories_page("default", page=2, page_size=2)

    assert out["count"] == 4
    assert len(out["results"]) == 2
    assert fake.get_all_calls == 1  # fallback keeps the full-pull behavior


def _provider_with_rows(tmp_path, rows):
    import lancedb
    import pyarrow as pa

    from agentstore.vector_stores.lancedb_s3 import LanceDBS3

    db = lancedb.connect(str(tmp_path))
    schema = pa.schema([("id", pa.string()), ("vector", pa.list_(pa.float32(), 2)), ("payload_json", pa.string())])
    table = db.create_table("t", schema=schema)
    table.add(rows)
    obj = LanceDBS3.__new__(LanceDBS3)
    obj._table = table
    obj._refresh = lambda force=False: None
    return obj


def test_list_page_escape_exactness_real_lancedb(tmp_path):
    """ESCAPE must make '_'/'%' literal: only test_user matches, not test-user/test%user
    (plan-review-verified wildcard bug). count_rows and list_page parity on real backend."""
    rows = [
        {"id": "a", "vector": [0.1, 0.2], "payload_json": json.dumps(_mk_payload("test_user", "a"))},
        {"id": "b", "vector": [0.1, 0.2], "payload_json": json.dumps(_mk_payload("test-user", "b"))},
        {"id": "c", "vector": [0.1, 0.2], "payload_json": json.dumps(_mk_payload("test%user", "c"))},
    ]
    prov = _provider_with_rows(tmp_path, rows)
    pred = _payload_like_pred(['"user_id": "test_user"'])
    assert prov.count_rows(pred) == 1
    page = prov.list_page(pred, 10, 0)
    assert [r.id for r in page] == ["a"]


def test_list_page_boundaries_real_lancedb(tmp_path):
    rows = [
        {"id": f"i{i}", "vector": [0.1, 0.2], "payload_json": json.dumps(_mk_payload("u", f"d{i}"))} for i in range(10)
    ]
    prov = _provider_with_rows(tmp_path, rows)
    pred = _payload_like_pred(['"user_id": "u"'])
    total = prov.count_rows(pred)
    assert total == 10
    pages = [prov.list_page(pred, 3, off) for off in (0, 3, 6, 9)]
    assert [len(p) for p in pages] == [3, 3, 3, 1]
    ids = [r.id for p in pages for r in p]
    assert sorted(ids) == [f"i{i}" for i in range(10)]  # count == union of pages (parity)
    assert prov.list_page(pred, 3, 30) == []  # offset beyond end


def test_list_page_excludes_vector_column_real_lancedb(tmp_path):
    rows = [{"id": "a", "vector": [0.1, 0.2], "payload_json": json.dumps(_mk_payload("u", "a"))}]
    prov = _provider_with_rows(tmp_path, rows)
    pred = _payload_like_pred(['"user_id": "u"'])
    out = prov.list_page(pred, 10, 0)
    assert out[0].payload["data"] == "a"
    projected = prov._table.search().select(["id", "payload_json"]).limit(1).to_list()
    assert all("vector" not in r for r in projected)  # projection chain intact on this path
