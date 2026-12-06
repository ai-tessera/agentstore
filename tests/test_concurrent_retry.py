"""LanceDB concurrent write retry tests (Plan A)"""

import pytest

pytestmark = pytest.mark.integration

from agentstore.vector_stores.lancedb_s3 import _is_concurrent_error, commit_with_retry


class TestIsConcurrentError:
    @pytest.mark.parametrize(
        "msg",
        [
            "Too many concurrent writes, please retry later",
            "Object was concurrently modified by another operation",
            "a concurrent commit raced this refresh",
            "transaction was preempted by concurrent transaction",
            "Commit conflict detected",
        ],
    )
    def test_concurrent_markers(self, msg):
        assert _is_concurrent_error(Exception(msg)) is True

    @pytest.mark.parametrize(
        "msg",
        [
            "Connection refused",
            "NoSuchKey",
            "table not found",
            "invalid vector dimension",
        ],
    )
    def test_non_concurrent(self, msg):
        assert _is_concurrent_error(Exception(msg)) is False


class TestCommitWithRetry:
    def test_succeeds_first_try(self):
        calls = []
        result = commit_with_retry(lambda: calls.append(1) or "ok", base_wait=0.01)
        assert result == "ok"
        assert len(calls) == 1

    def test_succeeds_after_retries(self):
        state = {"n": 0}

        def flaky():
            state["n"] += 1
            if state["n"] < 3:
                raise Exception("Too many concurrent writes, please retry later")
            return "ok"

        result = commit_with_retry(flaky, base_wait=0.01)
        assert result == "ok"
        assert state["n"] == 3

    def test_non_concurrent_raises_immediately(self):
        state = {"n": 0}

        def bad():
            state["n"] += 1
            raise ValueError("invalid dimension")

        with pytest.raises(ValueError):
            commit_with_retry(bad, base_wait=0.01)
        assert state["n"] == 1

    def test_exhausts_attempts(self):
        def always_conflict():
            raise Exception("concurrently modified by another operation")

        with pytest.raises(Exception, match="concurrently modified"):
            commit_with_retry(always_conflict, max_attempts=3, base_wait=0.01)
