"""Identity normalization tests (p3-s5 Part B)

User_id normalization spec: all memory reads/writes normalized to canonical_user_id,
input user_id only retained in metadata.origin_user_id.
"""

import os

import pytest

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService


class TestCanonicalUserIdConfig:
    def test_default_when_not_configured(self):
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        assert config.canonical_user_id == "default"

    def test_explicit_value(self, tmp_path):
        cfg_file = tmp_path / "cfg.yaml"
        cfg_file.write_text("identity:\n  user_id: alice\n")
        config = AgentStoreConfig(str(cfg_file))
        assert config.canonical_user_id == "alice"


class TestResolveUserId:
    @pytest.fixture
    def service(self):
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        return MemoryService(config)

    def test_same_as_canonical_no_origin(self, service):
        uid, origin = service._resolve_user_id("default")
        assert uid == "default"
        assert origin is None

    def test_empty_no_origin(self, service):
        uid, origin = service._resolve_user_id("")
        assert uid == "default"
        assert origin is None

    def test_none_no_origin(self, service):
        uid, origin = service._resolve_user_id(None)
        assert uid == "default"
        assert origin is None

    def test_different_gets_origin(self, service):
        uid, origin = service._resolve_user_id("zhangsan")
        assert uid == "default"
        assert origin == "zhangsan"
