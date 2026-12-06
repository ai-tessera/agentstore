"""lancedb_s3 filtered search regression (p6-s3: bug fix for truncate-before-filter causing sparse types to always return empty)

No S3 connection: use __new__ to construct + inject local embedded lancedb table, pure local determinism.
Scenario: 50 type=episode entries (vector nearly collinear with query) + 1 type=rule entry (vector offset,
outside top-3); filtering for type=rule with old impl (limit(top_k) before filter) always returns empty.
"""

import lancedb
import pytest

from agentstore.vector_stores.lancedb_s3 import LanceDBS3

DIMS = 64


def _vec(main_axis: int, tilt: float = 0.0) -> list[float]:
    v = [0.0] * DIMS
    v[main_axis] = 1.0
    if tilt:
        v[(main_axis + 1) % DIMS] = tilt
    return v


@pytest.fixture
def provider(tmp_path):
    db = lancedb.connect(str(tmp_path / "db"))
    data = []
    # 50 episode entries: near-collinear with query vector (will fill raw top_k)
    for i in range(50):
        data.append({"id": f"ep{i}", "vector": _vec(0, tilt=0.01 * (i % 3)), "payload_json": '{"type": "episode"}'})
    # 1 rule entry: vector offset (cosine lower than all episodes, but within broad recall range)
    data.append({"id": "rule1", "vector": _vec(1), "payload_json": '{"type": "rule"}'})
    table = db.create_table("mem0", data=data)

    obj = LanceDBS3.__new__(LanceDBS3)
    obj._table = table
    obj.distance_metric = "cosine"
    return obj


class TestFilteredSearch:
    def test_sparse_type_filter_found(self, provider):
        # rule vector offset from query → raw top-3 excludes it; after filter must still hit
        res = provider.search(query=None, vectors=_vec(0), top_k=3, filters={"type": "rule"})
        assert [r.id for r in res] == ["rule1"]

    def test_unfiltered_topk_unchanged(self, provider):
        res = provider.search(query=None, vectors=_vec(0), top_k=3)
        assert len(res) == 3 and all(r.payload["type"] == "episode" for r in res)

    def test_filter_result_capped_at_topk(self, provider):
        res = provider.search(query=None, vectors=_vec(0), top_k=5, filters={"type": "episode"})
        assert len(res) == 5


# ---------------------------------------------------------------------------
# F7/#19: cross-connection (≈ cross-process/cross-device) visibility and _refresh
# ---------------------------------------------------------------------------


class TestCrossConnectionVisibility:
    def test_stale_handle_then_refresh(self, tmp_path):
        """Another connection commits new version: old handle invisible (baseline), visible after _refresh"""
        import lancedb

        dbdir = str(tmp_path / "db2")
        c1 = lancedb.connect(dbdir)
        t1 = c1.create_table("mem0", data=[{"id": "a", "vector": _vec(0), "payload_json": "{}"}])
        c2 = lancedb.connect(dbdir)  # second connection ≈ second device
        t2 = c2.open_table("mem0")

        obj2 = LanceDBS3.__new__(LanceDBS3)
        obj2._table = t2
        obj2.distance_metric = "cosine"
        obj2.collection_name = "mem0"

        t1.add([{"id": "b", "vector": _vec(1), "payload_json": "{}"}])
        assert (
            t2.count_rows() == 1
        )  # baseline: stale handle cannot see other connection's commit (F7/#19 root cause unit-level reproduction)
        assert obj2.col_info()["count"] == 2  # col_info embeds _refresh → visible

    def test_refresh_failure_degrades_gracefully(self, tmp_path):
        """checkout_latest unavailable → reopen table; fail again → keep old view, no throw"""

        class _StaleTable:
            def __init__(self):
                self.checkout_calls = 0

            def checkout_latest(self):
                self.checkout_calls += 1
                raise AttributeError("old lancedb")

            def search(self):
                return self

            def limit(self, n):
                return self

            def to_list(self):
                return []

        class _DB:
            def __init__(self, fail):
                self._fail = fail
                self.open_calls = 0

            def open_table(self, name):
                self.open_calls += 1
                if self._fail:
                    raise RuntimeError("s3 down")
                return _StaleTable()

        obj = LanceDBS3.__new__(LanceDBS3)
        obj._table = _StaleTable()
        obj.db = _DB(fail=False)
        obj.distance_metric = "cosine"
        obj.collection_name = "mem0"
        obj.list()  # AttributeError → reopen succeeds
        assert obj.db.open_calls == 1

        obj2 = LanceDBS3.__new__(LanceDBS3)
        obj2._table = _StaleTable()
        obj2.db = _DB(fail=True)
        obj2.distance_metric = "cosine"
        obj2.collection_name = "mem0"
        out = obj2.list()  # reopen also fails → no throw, keep old view
        assert out == [[]]

    def test_upsert_converges_single_row(self, tmp_path):
        """F7/#20b: same id repeated upsert (retry/dual-device replay) converges to single row with latest content"""
        import lancedb

        db = lancedb.connect(str(tmp_path / "db3"))
        table = db.create_table("mem0", data=[{"id": "seed", "vector": _vec(0), "payload_json": '{"seed": true}'}])
        obj = LanceDBS3.__new__(LanceDBS3)
        obj._table = table
        obj.distance_metric = "cosine"

        obj.upsert(vectors=[_vec(1)], payloads=[{"data": "v1", "type": "task"}], ids=["card-1"])
        obj.upsert(vectors=[_vec(2)], payloads=[{"data": "v2", "type": "task"}], ids=["card-1"])
        obj.upsert(vectors=[_vec(2)], payloads=[{"data": "v2", "type": "task"}], ids=["card-1"])

        rows = [o for o in obj.list()[0] if o.id == "card-1"]
        assert len(rows) == 1
        assert rows[0].payload["data"] == "v2"
