"""Cursor enroll tests — MCP add_messages → sync/cursor.json enrollment

Verify the §1.6 path: when add_messages receives request_metadata.source,
the session is enrolled in sync/cursor.json so consolidation's _pending_sessions
can discover it.

Prior to the fix, MCP add_memory (mcp_server.py) did not pass request_metadata,
so cursor enroll never fired and consolidation never saw MCP-sourced sessions.
"""

import json
import os
import time

import pytest

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService


class _DictFakeStorage:
    """In-memory storage that remembers writes for later reads."""

    def __init__(self):
        self._store: dict[str, str] = {}

    async def store(self, path, data, overwrite=False):
        self._store[path] = data
        return f"s3://fake/{path}"

    def open(self, path):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _cm():
            if path in self._store:
                from io import BytesIO

                yield BytesIO(self._store[path].encode("utf-8"))
            else:
                raise FileNotFoundError(path)

        return _cm()


class _FakeMem0:
    def add(self, **kwargs):
        return {"results": [{"memory": "m1", "event": "ADD"}]}


@pytest.fixture
def service():
    svc = MemoryService(AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"]))
    svc._memory = _FakeMem0()
    svc._storage = _DictFakeStorage()
    svc._device_id = "testdev"  # Pin daily aggregate session suffix (no real ~/.agentstore/device_id I/O)
    return svc


class TestCursorEnroll:
    @pytest.mark.asyncio
    async def test_cursor_enrolled_with_source(self, service):
        """add_messages with request_metadata.source → cursor.json entry created"""
        result = await service.add_messages(
            [{"role": "user", "content": "MCP 写入"}],
            user_id="u1",
            session_id="ses_mcp_001",
            request_metadata={"source": "mcp", "directory": "/work/agentstore"},
        )
        assert result["session_id"] == "ses_mcp_001"
        cursor = json.loads(service._storage._store.get("sync/cursor.json", "{}"))
        assert "ses_mcp_001" in cursor
        entry = cursor["ses_mcp_001"]
        assert entry["directory"] == "/work/agentstore"
        assert entry["messages"] == 1
        assert entry["updated"] > 0

    @pytest.mark.asyncio
    async def test_cursor_idempotent_repeated_add(self, service):
        """Second add_messages to same session_id does not overwrite cursor entry"""
        await service.add_messages(
            [{"role": "user", "content": "first"}],
            user_id="u1",
            session_id="ses_mcp_002",
            request_metadata={"source": "mcp", "directory": "/work/X"},
        )
        first_cursor = json.loads(service._storage._store["sync/cursor.json"])
        first_updated = first_cursor["ses_mcp_002"]["updated"]
        await service.add_messages(
            [{"role": "user", "content": "second"}],
            user_id="u1",
            session_id="ses_mcp_002",
            request_metadata={"source": "mcp", "directory": "/work/Y"},
        )
        second_cursor = json.loads(service._storage._store["sync/cursor.json"])
        assert second_cursor["ses_mcp_002"]["updated"] == first_updated
        assert second_cursor["ses_mcp_002"]["directory"] == "/work/X"

    @pytest.mark.asyncio
    async def test_no_source_skips_enroll(self, service):
        """add_messages without request_metadata.source → cursor.json NOT written"""
        await service.add_messages(
            [{"role": "user", "content": "bare"}],
            user_id="u1",
            session_id="ses_no_source",
        )
        assert "sync/cursor.json" not in service._storage._store

        await service.add_messages(
            [{"role": "user", "content": "bare"}],
            user_id="u1",
            session_id="ses_empty_meta",
            request_metadata={},
        )
        assert "sync/cursor.json" not in service._storage._store

    @pytest.mark.asyncio
    async def test_daily_aggregate_enrolled_with_source(self, service):
        """Bare writes (no session_id) with source → manual-adds-YYYYMMDD-{device} enrolled"""
        await service.add_messages(
            [{"role": "user", "content": "随手记"}],
            user_id="u1",
            request_metadata={"source": "mcp"},
        )
        daily = f"manual-adds-{time.strftime('%Y%m%d')}-testdev"
        cursor = json.loads(service._storage._store.get("sync/cursor.json", "{}"))
        assert daily in cursor
        assert cursor[daily]["messages"] == 1

    @pytest.mark.asyncio
    async def test_sessions_with_different_sources_coexist(self, service):
        """Cursor entries from different sources (mcp, opencode) coexist"""
        await service.add_messages(
            [{"role": "user", "content": "a"}],
            user_id="u1",
            session_id="ses_mcp",
            request_metadata={"source": "mcp"},
        )
        await service.add_messages(
            [{"role": "user", "content": "b"}],
            user_id="u1",
            session_id="ses_plug",
            request_metadata={"source": "opencode"},
        )
        cursor = json.loads(service._storage._store["sync/cursor.json"])
        assert "ses_mcp" in cursor
        assert "ses_plug" in cursor

    @pytest.mark.asyncio
    async def test_cursor_enrolled_without_directory(self, service):
        """add_messages with source but directory=None → cursor entry has empty directory"""
        await service.add_messages(
            [{"role": "user", "content": "MCP"}],
            user_id="u1",
            session_id="ses_mcp_003",
            request_metadata={"source": "mcp"},
        )
        cursor = json.loads(service._storage._store.get("sync/cursor.json", "{}"))
        assert "ses_mcp_003" in cursor
        assert cursor["ses_mcp_003"]["directory"] == ""
