"""LLM client config loading unit tests"""

import os

import pytest
import yaml

from agentstore.llm_client import AgentStoreConfig, _detect_embedding_dims, _resolve_env_vars


class TestEnvVarResolution:
    def test_simple_substitution(self):
        os.environ["TEST_VAR"] = "hello"
        result = _resolve_env_vars("${TEST_VAR}")
        assert result == "hello"

    def test_nested_dict(self):
        os.environ["TEST_KEY"] = "secret"
        result = _resolve_env_vars({"a": "${TEST_KEY}", "b": {"c": "${TEST_KEY}"}})
        assert result["a"] == "secret"
        assert result["b"]["c"] == "secret"

    def test_no_substitution_needed(self):
        result = _resolve_env_vars({"a": "plain", "b": 123})
        assert result["a"] == "plain"
        assert result["b"] == 123

    def test_missing_env_var(self):
        result = _resolve_env_vars("${NONEXISTENT_VAR_XYZ}")
        assert result == "${NONEXISTENT_VAR_XYZ}"


class TestEmbeddingDims:
    def test_nomic(self):
        assert _detect_embedding_dims({"model": "nomic-embed-text"}) == 768

    def test_qwen3_embedding(self):
        assert _detect_embedding_dims({"model": "qwen3-embedding:4b"}) == 2560

    def test_openai(self):
        assert _detect_embedding_dims({"model": "text-embedding-3-small"}) == 1536

    def test_unknown_model(self):
        assert _detect_embedding_dims({"model": "some-unknown-model"}) == 2560


class TestAgentStoreConfig:
    @pytest.fixture
    def config_file(self, tmp_path):
        config = {
            "storage": {
                "backend": "local",
                "path": str(tmp_path / "data"),
            },
            "vector_store": {
                "provider": "lancedb_s3",
                "lancedb_s3": {"s3_uri": "s3://test/vectors/"},
            },
            "llm": {
                "provider": "ollama",
                "config": {"model": "qwen3:latest", "ollama_base_url": "http://localhost:11434"},
            },
            "embedder": {
                "provider": "ollama",
                "config": {"model": "qwen3-embedding:4b", "ollama_base_url": "http://localhost:11434"},
            },
        }
        path = tmp_path / "config.yaml"
        with open(path, "w") as f:
            yaml.dump(config, f)
        return str(path)

    def test_load(self, config_file):
        config = AgentStoreConfig(config_file)
        assert config.storage["backend"] == "local"
        assert config.llm["provider"] == "ollama"

    def test_s3_budget_defaults(self, config_file):
        config = AgentStoreConfig(config_file)
        assert config.daily_s3_ops_limit == 30000
        assert config.daily_s3_bytes_limit == 3 * 1024**3

    def test_s3_budget_zero_disables_dimension(self, tmp_path):
        cfg = tmp_path / "c.yaml"
        cfg.write_text(
            """
budget:
  daily_s3_ops_limit: 0
  daily_s3_bytes_limit: 0
"""
        )
        config = AgentStoreConfig(str(cfg))
        assert config.daily_s3_ops_limit == 0
        assert config.daily_s3_bytes_limit == 0

    def test_llm_rate_limit_defaults(self, config_file):
        config = AgentStoreConfig(config_file)
        assert config.llm_calls_per_minute_limit == 60
        assert config.llm_calls_per_session_per_minute_limit == 10

    def test_llm_rate_limit_zero_disables(self, tmp_path):
        cfg = tmp_path / "c.yaml"
        cfg.write_text(
            """
budget:
  llm_calls_per_minute_limit: 0
  llm_calls_per_session_per_minute_limit: 0
"""
        )
        config = AgentStoreConfig(str(cfg))
        assert config.llm_calls_per_minute_limit == 0
        assert config.llm_calls_per_session_per_minute_limit == 0

    def test_build_mem0_config(self, config_file):
        config = AgentStoreConfig(config_file)
        mem0_config = config.build_mem0_config()
        assert mem0_config["llm"]["provider"] == "ollama"
        assert mem0_config["embedder"]["provider"] == "ollama"
        assert mem0_config["vector_store"]["provider"] == "lancedb_s3"
        assert mem0_config["vector_store"]["config"]["embedding_model_dims"] == 2560

    def test_build_mem0_config_history_db_relocated(self, config_file, monkeypatch, tmp_path):
        """history.db relocated from mem0's default ~/.mem0 into the agentstore state
        dir (governance decision 2026-12-17); parent dir auto-created because mem0's
        SQLiteManager does not makedirs."""
        fake_home = tmp_path / "home"
        fake_home.mkdir()
        monkeypatch.setenv("HOME", str(fake_home))
        mem0_config = AgentStoreConfig(config_file).build_mem0_config()
        assert mem0_config["history_db_path"] == str(fake_home / ".agentstore" / "history.db")
        assert (fake_home / ".agentstore").is_dir()

    def test_get_storage_config(self, config_file):
        config = AgentStoreConfig(config_file)
        storage = config.get_storage_config()
        assert storage["backend"] == "local"

    def test_get_storage_config_s3_prefix(self, tmp_path):
        """storage.s3.prefix optional prefix isolation (benchmark/multi-env shared bucket): appended to storage_path"""
        cfg = tmp_path / "c.yaml"
        cfg.write_text(
            """
storage:
  backend: s3
  s3:
    endpoint_url: http://x
    bucket: mybucket
    prefix: benchmark
    access_key: a
    secret_key: b
""",
            encoding="utf-8",
        )
        storage = AgentStoreConfig(str(cfg)).get_storage_config()
        assert storage["storage_path"] == "s3://mybucket/benchmark/"

    def test_get_storage_config_s3_no_prefix_unchanged(self, tmp_path):
        """Behavior unchanged when prefix is not configured (backward compatibility)"""
        cfg = tmp_path / "c.yaml"
        cfg.write_text(
            """
storage:
  backend: s3
  s3:
    endpoint_url: http://x
    bucket: mybucket
    access_key: a
    secret_key: b
""",
            encoding="utf-8",
        )
        storage = AgentStoreConfig(str(cfg)).get_storage_config()
        assert storage["storage_path"] == "s3://mybucket/"

    def test_file_not_found(self):
        with pytest.raises(FileNotFoundError):
            AgentStoreConfig("/nonexistent/config.yaml")
