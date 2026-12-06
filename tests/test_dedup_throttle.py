"""Exact-hash dedup throttle tests (F2 2026-12-05)

The post-write full-table sweep re-reads every memory row (~19MB vector-side on
S3 lancedb); at capture cadence that dominates vectors-scope S3 traffic. The gate
runs the sweep at most once per configured interval per uid; interval <= 0 disables
throttling (legacy sweep-on-every-write).

No network: MemoryService.__new__ + SimpleNamespace config, fully deterministic.
"""

import os
from types import SimpleNamespace

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from agentstore.memory_service import MemoryService


def _svc(interval: float) -> MemoryService:
    svc = MemoryService.__new__(MemoryService)
    svc._config = SimpleNamespace(exact_hash_dedup_interval_seconds=interval)
    svc._last_exact_hash_dedup = {}
    return svc


class TestExactHashDedupThrottle:
    def test_first_write_always_due(self):
        assert _svc(600)._exact_hash_dedup_due("u1") is True

    def test_second_write_within_interval_skipped(self):
        svc = _svc(600)
        assert svc._exact_hash_dedup_due("u1") is True
        assert svc._exact_hash_dedup_due("u1") is False

    def test_due_again_after_interval(self):
        svc = _svc(600)
        assert svc._exact_hash_dedup_due("u1") is True
        svc._last_exact_hash_dedup["u1"] -= 601  # simulate interval elapsed
        assert svc._exact_hash_dedup_due("u1") is True

    def test_interval_zero_disables_throttle(self):
        svc = _svc(0)
        assert svc._exact_hash_dedup_due("u1") is True
        assert svc._exact_hash_dedup_due("u1") is True

    def test_throttle_is_per_uid(self):
        svc = _svc(600)
        assert svc._exact_hash_dedup_due("u1") is True
        assert svc._exact_hash_dedup_due("u2") is True
        assert svc._exact_hash_dedup_due("u1") is False

    def test_new_instance_without_init_attrs_uses_defaults(self):
        """Objects built via __new__ with bare SimpleNamespace config (no interval
        key, no throttle dict) must default to interval=600 and lazy state."""
        svc = MemoryService.__new__(MemoryService)
        svc._config = SimpleNamespace()
        assert svc._exact_hash_dedup_due("u1") is True
        assert svc._exact_hash_dedup_due("u1") is False
