"""lancedb_s3 list() column projection (F4, 2026-12-03)

list() excludes the vector column via .select() on the empty query builder, removing the
1024-dim float32 payload from full-pool scans (measured ~2.46GB per get_all on a 21MB
table). Covers: projection column set, output equivalence, fallback on select failure,
and a real-lancedb integration check of the select chain on the installed version.
"""

from unittest.mock import MagicMock

from agentstore.vector_stores.lancedb_s3 import LanceDBS3


def _provider(rows=None) -> LanceDBS3:
    obj = LanceDBS3.__new__(LanceDBS3)
    obj._table = MagicMock()
    obj._table.schema.names = ["id", "vector", "payload_json"]
    obj._refresh = lambda force=False: None
    qb = MagicMock()
    qb.select.return_value = qb
    qb.limit.return_value = qb
    qb.to_list.return_value = list(rows or [])
    obj._table.search.return_value = qb
    return obj, qb


ROWS = [
    {"id": "a", "payload_json": '{"type": "auto_capture", "user_id": "default"}'},
    {"id": "b", "payload_json": '{"type": "episode", "goal": "g"}'},
]


def test_list_projects_non_vector_columns():
    obj, qb = _provider(ROWS)
    outputs = obj.list()
    qb.select.assert_called_once_with(["id", "payload_json"])
    assert {o.id for o in outputs[0]} == {"a", "b"}
    assert outputs[0][0].payload["type"] == "auto_capture"  # payload_json parse intact


def test_list_filters_still_client_side():
    obj, qb = _provider(ROWS)
    outputs = obj.list(filters={"type": "episode"})
    assert len(outputs[0]) == 1 and outputs[0][0].id == "b"


def test_list_fallback_on_select_failure():
    obj = _provider(ROWS)[0]
    qb_fail = MagicMock()
    qb_fail.select.side_effect = TypeError("select unsupported")
    qb_ok = MagicMock()
    qb_ok.limit.return_value = qb_ok
    qb_ok.to_list.return_value = list(ROWS)
    obj._table.search.side_effect = [qb_fail, qb_ok]
    outputs = obj.list()
    assert {o.id for o in outputs[0]} == {"a", "b"}  # full-column fallback preserved output


def test_list_real_lancedb_projection(tmp_path):
    """Integration with the installed lancedb: the select chain works on a real local
    table and projected rows do not materialize the vector column."""
    import lancedb
    import pyarrow as pa

    db = lancedb.connect(str(tmp_path))
    schema = pa.schema([("id", pa.string()), ("vector", pa.list_(pa.float32(), 2)), ("payload_json", pa.string())])
    table = db.create_table("t", schema=schema)
    table.add(
        [
            {"id": "a", "vector": [0.1, 0.2], "payload_json": '{"type": "auto_capture"}'},
            {"id": "b", "vector": [0.3, 0.4], "payload_json": '{"type": "episode", "goal": "g"}'},
        ]
    )
    obj = LanceDBS3.__new__(LanceDBS3)
    obj._table = table
    obj._refresh = lambda force=False: None
    outputs = obj.list()
    assert {o.id for o in outputs[0]} == {"a", "b"}
    # Projection actually applied at the Lance layer: select-chain rows lack the vector key
    projected = table.search().select(["id", "payload_json"]).limit(10).to_list()
    assert projected and all("vector" not in r for r in projected)
