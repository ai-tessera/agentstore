"""keyword_search (BM25 full-text leg, mem0 v1.1 hybrid pipeline extension point) tests

Real local lancedb (tmp_path), zero network, zero LLM.
Contract: search() keeps pure vector cosine scores (mem0 uses semantic scores for fusion & threshold gating);
keyword_search() returns raw BM25 scores, hub short texts without query terms should not appear;
hybrid=False / FTS index missing / query errors return None or empty table, never affecting the main retrieval path.
"""

import lancedb

from agentstore.vector_stores.lancedb_s3 import LanceDBS3

DIMS = 64


def _vec(main_axis: int, tilt: float = 0.0) -> list[float]:
    v = [0.0] * DIMS
    v[main_axis] = 1.0
    if tilt:
        v[(main_axis + 1) % DIMS] = tilt
    return v


def _make_provider(tmp_path, hybrid=True):
    db = lancedb.connect(str(tmp_path / "db"))
    data = [
        # hub short text: vector collinear with query (pure vector ranked #1), but contains no query keywords
        {"id": "hub", "vector": _vec(0), "payload_json": '{"data": "用户名叫张三"}'},
        # relevant doc: vector orthogonal (pure vector ranked last), contains query keywords
        {
            "id": "rel",
            "vector": _vec(1),
            "payload_json": '{"data": "Sean Heelan 的 o3 system prompt 用于发现 CVE-2025-37899"}',
        },
        # noise: vector orthogonal, no keywords
        {"id": "noise", "vector": _vec(2), "payload_json": '{"data": "今天天气不错适合散步"}'},
    ]
    table = db.create_table("mem0", data=data)
    obj = LanceDBS3.__new__(LanceDBS3)
    obj._table = table
    obj.distance_metric = "cosine"
    obj._hybrid = hybrid
    return obj


class TestKeywordSearch:
    def test_fts_index_created_idempotent(self, tmp_path):
        """FTS index auto-created; idempotent on repeated calls"""
        obj = _make_provider(tmp_path)
        obj._ensure_fts_index()
        assert obj._hybrid is True
        assert any(i.index_type == "FTS" for i in obj._table.list_indices())
        obj._ensure_fts_index()  # second call: already exists, returns directly
        assert len([i for i in obj._table.list_indices() if i.index_type == "FTS"]) == 1

    def test_keyword_hit_excludes_hub(self, tmp_path):
        """BM25 leg: keyword-match docs hit with positive score; hub short texts (no keywords) excluded"""
        obj = _make_provider(tmp_path)
        obj._ensure_fts_index()
        res = obj.keyword_search(query="o3 提示词是啥", top_k=3)
        assert res is not None and len(res) > 0
        ids = [r.id for r in res]
        assert "rel" in ids and "hub" not in ids
        assert all(r.score is not None and r.score > 0 for r in res)
        # payload parsed correctly (mem0 fusion needs payload metadata)
        assert all(isinstance(r.payload, dict) for r in res)

    def test_chinese_keyword_hit(self, tmp_path):
        """ICU tokenizer: pure Chinese keyword query hits matching doc"""
        obj = _make_provider(tmp_path)
        obj._ensure_fts_index()
        res = obj.keyword_search(query="散步", top_k=3)
        assert [r.id for r in res] == ["noise"]

    def test_no_match_returns_empty(self, tmp_path):
        """Query terms absent in corpus: empty table (not None—FTS itself functional, mem0 treats as 0 score)"""
        obj = _make_provider(tmp_path)
        obj._ensure_fts_index()
        res = obj.keyword_search(query="不存在的词xyz", top_k=3)
        assert res == []

    def test_filters_applied(self, tmp_path):
        """filters client-side filtering works, does not affect broad recall"""
        obj = _make_provider(tmp_path)
        obj._ensure_fts_index()
        res = obj.keyword_search(query="o3 提示词是啥", top_k=3, filters={"type": "rule"})
        assert res == []  # rel has no type=rule, filtered to empty

    def test_hybrid_disabled_returns_none(self, tmp_path):
        """hybrid=False: keyword_search returns None, mem0 degrades to pure semantic"""
        obj = _make_provider(tmp_path, hybrid=False)
        obj._ensure_fts_index()  # returns early, no index created
        assert obj.keyword_search(query="o3", top_k=3) is None

    def test_fts_missing_returns_none(self, tmp_path):
        """FTS index missing: return None without exception (mem0 degrades to pure semantic)"""
        obj = _make_provider(tmp_path)  # intentionally no FTS index
        assert obj.keyword_search(query="o3", top_k=3) is None

    def test_query_none_returns_none(self, tmp_path):
        obj = _make_provider(tmp_path)
        obj._ensure_fts_index()
        assert obj.keyword_search(query=None, top_k=3) is None


class TestSearchStaysPureVector:
    """search() must stay pure vector cosine—mem0 uses it as semantic score for threshold gating"""

    def test_hub_wins_vector_search(self, tmp_path):
        obj = _make_provider(tmp_path)
        obj._ensure_fts_index()
        res = obj.search(query="o3 提示词是啥", vectors=_vec(0), top_k=3)
        assert res[0].id == "hub"
        assert res[0].score > 0.9  # 1 - cosine_distance, collinear ≈ 1

    def test_query_none_pure_vector(self, tmp_path):
        obj = _make_provider(tmp_path)
        res = obj.search(query=None, vectors=_vec(0), top_k=2)
        assert res[0].id == "hub"


class TestEnsureFtsDegradation:
    def test_create_failure_disables_hybrid(self, tmp_path):
        """FTS creation fails and confirmed absent → keyword_search disabled, service unaffected"""
        from unittest.mock import MagicMock

        obj = _make_provider(tmp_path)
        obj._table.create_index = MagicMock(side_effect=RuntimeError("S3 抖动"))
        obj._ensure_fts_index()
        assert obj._hybrid is False

    def test_concurrent_race_keeps_hybrid(self, tmp_path):
        """Create fails but another device already built index (list_indices visible) → keep hybrid"""
        from unittest.mock import MagicMock

        obj = _make_provider(tmp_path)
        real_create = obj._table.create_index

        def _race(*args, **kwargs):
            real_create(*args, **kwargs)  # simulate another device already created it
            raise RuntimeError("commit conflict")

        obj._table.create_index = MagicMock(side_effect=_race)
        obj._ensure_fts_index()
        assert obj._hybrid is True
        assert any(i.index_type == "FTS" for i in obj._table.list_indices())
