"""Observation date anchoring tests (p4 benchmark date drift fix)

Mem0 OSS extraction anchors relative time to system today; when replaying
historical sessions (benchmark/re-import), the observation date is injected
into the extraction prompt via the optional timestamp parameter.
"""

import os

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
    def __init__(self):
        self.add_kwargs = None

    def add(self, **kwargs):
        self.add_kwargs = kwargs
        return {"results": [{"memory": "m1", "event": "ADD"}]}


@pytest.fixture
def service():
    svc = MemoryService(AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"]))
    svc._memory = _FakeMem0()
    svc._storage = _FakeStorage()
    return svc


class TestAddTimestamp:
    @pytest.mark.asyncio
    async def test_timestamp_injects_grounding_prompt(self, service):
        # 2023-05-07 15:27 UTC
        await service.add_messages(
            [{"role": "user", "content": "Caroline: I went to a support group yesterday"}],
            user_id="u1",
            session_id="s1",
            timestamp=1683473220,
        )
        prompt = service._memory.add_kwargs.get("prompt", "")
        assert "2023-05-07" in prompt
        assert "TEMPORAL GROUNDING" in prompt

    @pytest.mark.asyncio
    async def test_no_timestamp_no_prompt(self, service):
        await service.add_messages(
            [{"role": "user", "content": "今天天气不错"}],
            user_id="u1",
            session_id="s1",
        )
        # Echo pollution guardrail: infer path prompt always carries guardrail instructions;
        # no date anchoring allowed when timestamp is absent
        prompt = service._memory.add_kwargs.get("prompt", "")
        assert "DEDUPLICATION CONTEXT RULE" in prompt
        assert "TEMPORAL GROUNDING" not in prompt

    @pytest.mark.asyncio
    async def test_timestamp_ignored_when_infer_false(self, service):
        await service.add_messages(
            [{"role": "user", "content": "verbatim"}],
            user_id="u1",
            session_id="s1",
            infer=False,
            timestamp=1683473220,
        )
        assert "prompt" not in service._memory.add_kwargs
