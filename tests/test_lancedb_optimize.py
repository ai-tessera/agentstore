"""lancedb_s3 periodic optimize trigger (P1: manifest O(N^2) growth bounds)

Pattern: __new__ + injected mock table, no S3 needed.
Covers: counter increments per commit (insert/delete), optimize fires at cadence,
disabled at 0, failure swallowed with counter kept for retry, re-entrant trigger skipped.
"""

import threading
from unittest.mock import MagicMock

from agentstore.vector_stores.lancedb_s3 import LanceDBS3


def _provider(cadence: int = 3) -> LanceDBS3:
    obj = LanceDBS3.__new__(LanceDBS3)
    obj._table = MagicMock()
    obj._refresh = lambda force=False: None
    obj._optimize_every_commits = cadence
    obj._commits_since_optimize = 0
    obj._optimize_lock = threading.Lock()
    return obj


def test_optimize_fires_at_cadence():
    obj = _provider(cadence=3)
    for _ in range(2):
        obj.insert(vectors=[[0.1]], payloads=[{}], ids=["a"])
    obj._table.optimize.assert_not_called()
    obj.insert(vectors=[[0.1]], payloads=[{}], ids=["b"])
    obj._table.optimize.assert_called_once()


def test_counter_resets_after_optimize():
    obj = _provider(cadence=2)
    for i in range(4):
        obj.insert(vectors=[[0.1]], payloads=[{}], ids=[f"r{i}"])
    assert obj._table.optimize.call_count == 2
    assert obj._commits_since_optimize == 0


def test_delete_also_counts():
    obj = _provider(cadence=2)
    obj.insert(vectors=[[0.1]], payloads=[{}], ids=["a"])
    obj.delete("a")
    obj._table.optimize.assert_called_once()


def test_disabled_at_zero():
    obj = _provider(cadence=0)
    for i in range(10):
        obj.insert(vectors=[[0.1]], payloads=[{}], ids=[f"r{i}"])
    obj._table.optimize.assert_not_called()


def test_failure_swallowed_and_retried_next_commit():
    obj = _provider(cadence=1)
    obj._table.optimize.side_effect = RuntimeError("s3 flaky")
    # never raises into the write path
    obj.insert(vectors=[[0.1]], payloads=[{}], ids=["a"])
    assert obj._commits_since_optimize == 1  # kept for retry
    obj._table.optimize.side_effect = None
    obj.insert(vectors=[[0.1]], payloads=[{}], ids=["b"])
    assert obj._table.optimize.call_count == 2
    assert obj._commits_since_optimize == 0


def test_concurrent_trigger_skipped():
    obj = _provider(cadence=1)
    obj._optimize_lock.acquire()  # simulate an optimize already running elsewhere
    try:
        obj.insert(vectors=[[0.1]], payloads=[{}], ids=["a"])
    finally:
        obj._optimize_lock.release()
    obj._table.optimize.assert_not_called()


def test_config_model_declares_field():
    from agentstore.vector_stores.lancedb_s3 import register_lancedb_s3

    register_lancedb_s3()
    import sys

    cfg_cls = sys.modules["mem0.configs.vector_stores.lancedb_s3"].LanceDBS3Config
    fields = cfg_cls.model_fields
    assert "optimize_every_commits" in fields
    assert fields["optimize_every_commits"].default == 50


def _provider_open_opt(threshold: int = 20) -> LanceDBS3:
    obj = LanceDBS3.__new__(LanceDBS3)
    obj._table = MagicMock()
    obj._commits_since_optimize = 0
    obj._optimize_on_open_fragments = threshold
    obj._optimize_on_open_done = False
    return obj


def test_open_optimize_fires_when_fragments_exceed():
    obj = _provider_open_opt(threshold=20)
    obj._table.stats.return_value = {"fragment_stats": {"num_fragments": 75}}
    obj._maybe_optimize_on_open()
    obj._table.optimize.assert_called_once()


def test_open_optimize_runs_only_once():
    obj = _provider_open_opt(threshold=20)
    obj._table.stats.return_value = {"fragment_stats": {"num_fragments": 75}}
    obj._maybe_optimize_on_open()
    obj._maybe_optimize_on_open()
    obj._table.optimize.assert_called_once()


def test_open_optimize_skips_below_threshold():
    obj = _provider_open_opt(threshold=20)
    obj._table.stats.return_value = {"fragment_stats": {"num_fragments": 5}}
    obj._maybe_optimize_on_open()
    obj._table.optimize.assert_not_called()


def test_open_optimize_flat_stats_shape():
    # Defensive shape fallback: num_fragments at top level
    obj = _provider_open_opt(threshold=20)
    obj._table.stats.return_value = {"num_fragments": 75}
    obj._maybe_optimize_on_open()
    obj._table.optimize.assert_called_once()


def test_open_optimize_disabled_at_zero():
    obj = _provider_open_opt(threshold=0)
    obj._table.stats.return_value = {"fragment_stats": {"num_fragments": 75}}
    obj._maybe_optimize_on_open()
    obj._table.optimize.assert_not_called()


def test_open_optimize_swallows_errors():
    obj = _provider_open_opt(threshold=20)
    obj._table.stats.return_value = {"fragment_stats": {"num_fragments": 75}}
    obj._table.optimize.side_effect = RuntimeError("s3 flaky")
    obj._maybe_optimize_on_open()  # never raises into the open path


def test_config_model_declares_open_optimize_field():
    from agentstore.vector_stores.lancedb_s3 import register_lancedb_s3

    register_lancedb_s3()
    import sys

    cfg_cls = sys.modules["mem0.configs.vector_stores.lancedb_s3"].LanceDBS3Config
    fields = cfg_cls.model_fields
    assert "optimize_on_open_fragments" in fields
    assert fields["optimize_on_open_fragments"].default == 20
