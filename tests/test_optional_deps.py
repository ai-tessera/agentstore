"""Actionable errors for missing optional dependencies (first-install feedback: startup guidance when portable runtime lacks fastembed)"""

import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService

_CONFIG = """
storage:
  backend: local
  path: /tmp/agentstore-test-optdeps
vector_store:
  provider: qdrant
  qdrant:
    path: /tmp/agentstore-test-optdeps-qdrant
    collection_name: t
    embedding_model_dims: 1024
llm:
  provider: openai
  config:
    model: dummy
    openai_base_url: http://127.0.0.1:9
    api_key: dummy
embedder:
  provider: fastembed
  config:
    model: intfloat/multilingual-e5-large
"""


class _BoomMemory:
    @staticmethod
    def from_config(_cfg):
        raise ImportError("FastEmbed is not installed.  Please install it using `pip install fastembed`")


@pytest.mark.asyncio
async def test_fastembed_missing_gives_actionable_error(monkeypatch, tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_CONFIG)
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    monkeypatch.setattr("agentstore.memory_service.Memory", _BoomMemory)

    with pytest.raises(RuntimeError) as exc:
        await svc.init()
    msg = str(exc.value)
    assert "does not include it" in msg
    assert "manual.md" in msg
    assert "hf-mirror" not in msg


class _OtherBoomMemory:
    @staticmethod
    def from_config(_cfg):
        raise ImportError("No module named 'some_unrelated_dep'")


@pytest.mark.asyncio
async def test_other_importerror_passthrough(monkeypatch, tmp_path):
    """Non-fastembed ImportError passes through as-is (not swallowed)"""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_CONFIG)
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    monkeypatch.setattr("agentstore.memory_service.Memory", _OtherBoomMemory)

    with pytest.raises(ImportError, match="some_unrelated_dep"):
        await svc.init()
