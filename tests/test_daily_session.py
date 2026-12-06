"""Bare-write daily aggregation session tests

add calls without an explicit session_id (CLI bare 'mem add' / API no-session writes)
are grouped into manual-adds-{YYYYMMDD}-{device_id} daily aggregation sessions, no longer generating
session-{ts}-{uuid8} single-message junk sessions polluting the session list
(2026-11-04 replay incident empirical evidence).
"""

import os
import time

import pytest

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService


class _FakeStorage:
    async def store(self, path, data, overwrite=False):
        return f"s3://fake/{path}"

    def open(self, path):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _cm():
            raise FileNotFoundError(path)
            yield  # pragma: no cover

        return _cm()


class _FakeMem0:
    def add(self, **kwargs):
        return {"results": [{"memory": "m1", "event": "ADD"}]}


@pytest.fixture
def service():
    svc = MemoryService(AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"]))
    svc._memory = _FakeMem0()
    svc._storage = _FakeStorage()
    svc._device_id = "testdev"  # Pin daily aggregate session suffix (no real ~/.agentstore/device_id I/O)
    return svc


class TestDailySession:
    @pytest.mark.asyncio
    async def test_no_session_id_groups_into_daily_session(self, service):
        """Bare writes grouped into manual-adds-{today's date}-{device}, not session-{ts}-{uuid8}"""
        result = await service.add_messages(
            [{"role": "user", "content": "随手记一条"}],
            user_id="u1",
        )
        daily = f"manual-adds-{time.strftime('%Y%m%d')}-testdev"  # exact suffixed name (fixture pins testdev)
        assert daily in result["session_path"]
        assert "session-" not in result["session_path"]

    @pytest.mark.asyncio
    async def test_explicit_session_id_unaffected(self, service):
        """Explicit session_id write path (plugin/importer) is unaffected"""
        result = await service.add_messages(
            [{"role": "user", "content": "插件写入"}],
            user_id="u1",
            session_id="ses_real_session",
        )
        assert "ses_real_session" in result["session_path"]
