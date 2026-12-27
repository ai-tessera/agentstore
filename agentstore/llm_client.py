"""AgentStore LLM/Embedding configuration loader

Reads config from config.yaml and builds the config dict needed by Mem0 `Memory.from_config()`.
Supports environment variable substitution (${VAR} syntax), no hardcoded credentials.
"""

import os
import re
from pathlib import Path
from typing import Any

import yaml

# ==============================================================================
# Environment variable substitution
#
# ${VAR_NAME} in config.yaml is replaced with the corresponding env var value.
# Example: api_key: ${OPENAI_API_KEY} → reads os.environ["OPENAI_API_KEY"]
# ==============================================================================

_ENV_PATTERN = re.compile(r"\$\{(\w+)\}")


def _resolve_env_vars(value: Any) -> Any:
    """Recursively replace ${VAR} in dict/list/string with env var values"""
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), m.group(0)), value)
    if isinstance(value, dict):
        return {k: _resolve_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_env_vars(v) for v in value]
    return value


# ==============================================================================
# Configuration loading
# ==============================================================================

# Dimension mapping for common embedding models (for automatic embedding_model_dims)
EMBEDDING_DIMS_MAP = {
    "nomic-embed-text": 768,
    "qwen3-embedding:4b": 2560,
    "qwen3-embedding:0.6b": 1024,
    "qwen3-embedding:8b": 4096,
    "text-embedding-3-small": 1536,
    "text-embedding-3-large": 3072,
    "text-embedding-ada-002": 1536,
    # fastembed / sentence-transformers local models
    "gte-large": 1024,  # thenlper/gte-large
    "gte-base": 768,  # thenlper/gte-base
    "multilingual-e5-large": 1024,  # intfloat/multilingual-e5-large (multilingual default, plan N1 verified significantly better Chinese recall)
    "bge-small-en-v1.5": 384,
    "bge-base-en-v1.5": 768,
    "bge-large-en-v1.5": 1024,
    "bge-m3": 1024,
}


def _detect_embedding_dims(embedder_config: dict) -> int:
    """Infer vector dimensions from embedding model name

    Looks up from mapping table first; falls back to 2560 (qwen3-embedding:4b) if not found.
    """
    model = embedder_config.get("model", "")
    for key, dims in EMBEDDING_DIMS_MAP.items():
        if key in model:
            return dims
    return 2560


class AgentStoreConfig:
    """AgentStore config loader

    Reads all config from config.yaml and builds the config dict for Mem0.

    Usage:
        config = AgentStoreConfig("config.yaml")
        mem0_config = config.build_mem0_config()
        memory = Memory.from_config(mem0_config)
    """

    def __init__(self, config_path: str = "config.yaml"):
        self.config_path = Path(config_path)
        if not self.config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")

        with open(self.config_path, encoding="utf-8") as f:
            raw = yaml.safe_load(f)

        # env section: inject process env vars (e.g. HF_HUB_OFFLINE), lower priority than existing shell env
        for k, v in (raw.get("env") or {}).items():
            os.environ.setdefault(k, str(v))

        self._config = _resolve_env_vars(raw)

    @property
    def storage(self) -> dict:
        return self._config.get("storage", {})

    @property
    def vector_store(self) -> dict:
        return self._config.get("vector_store", {})

    @property
    def llm(self) -> dict:
        return self._config.get("llm", {})

    @property
    def embedder(self) -> dict:
        return self._config.get("embedder", {})

    @property
    def canonical_user_id(self) -> str:
        """Canonical user_id (identity normalization namespace, p3-s5 Part B)

        All memory reads/writes are normalized to this ID; default "default".
        """
        return self._config.get("identity", {}).get("user_id", "default")

    @property
    def memory(self) -> dict:
        """Memory read/write behavior config"""
        return self._config.get("memory", {})

    @property
    def list_top_k(self) -> int:
        """get_all upper limit (mem0 get_all default top_k=20 silently truncates, explicitly amplify)"""
        return int(self.memory.get("list_top_k", 10000))

    @property
    def exact_hash_dedup_interval_seconds(self) -> float:
        """Min seconds between full-table exact-hash dedup sweeps per user (F2 2026-12-05).

        The post-write sweep re-reads every memory row; at capture cadence that dominates
        vectors-scope S3 traffic. Default 600s: duplicates may persist until the next sweep
        (hygiene only). 0 disables the throttle (sweep on every write, legacy behavior).
        """
        return float(self.memory.get("exact_hash_dedup_interval_seconds", 600))

    @property
    def include_profiles(self) -> bool:
        """Phase-2 retrieval bucketing (pland #34): append persona profile pages after the
        fact top-k via a separate channel. Default off until the full A/B validates."""
        return bool(self.memory.get("include_profiles", False))

    @property
    def profiles_top_m(self) -> int:
        """Max profile pages appended per search (over-personalization brake)."""
        return int(self.memory.get("profiles_top_m", 2))

    @property
    def profiles_max_chars(self) -> int:
        """Total char budget for appended profile pages (over-personalization brake)."""
        return int(self.memory.get("profiles_max_chars", 1500))

    @property
    def sync(self) -> dict:
        """Event sync service config (p3-s6)"""
        return self._config.get("sync", {})

    @property
    def sync_targets(self) -> list[dict]:
        """Normalized sync target list (multi-agent support, pland #37)

        Each target has url, directory, agent keys; filesystem targets (type=filesystem + path,
        for codex rollout backup) are passed through with defaults filled. If sync.targets list
        is configured, return it directly; otherwise synthesize one target from legacy
        sync.opencode_url + sync.directory.
        """
        sync_cfg = self.sync
        raw = sync_cfg.get("targets")
        if raw:
            out = []
            global_dir = sync_cfg.get("directory", "")
            for t in raw:
                if isinstance(t, str):
                    out.append({"url": t.rstrip("/"), "directory": global_dir, "agent": "opencode"})
                elif isinstance(t, dict):
                    if t.get("type") == "filesystem":
                        out.append(
                            {
                                "type": "filesystem",
                                "path": t["path"],
                                "directory": t.get("directory", global_dir),
                                "agent": t.get("agent", "codex"),
                            }
                        )
                    else:
                        out.append(
                            {
                                "url": t["url"].rstrip("/"),
                                "directory": t.get("directory", global_dir),
                                "agent": t.get("agent", "opencode"),
                            }
                        )
            return out
        url = sync_cfg.get("opencode_url", "http://127.0.0.1:4096").rstrip("/")
        return [{"url": url, "directory": sync_cfg.get("directory", ""), "agent": "opencode"}]

    @property
    def consolidation(self) -> dict:
        """Episode consolidation service config (p6)"""
        return self._config.get("consolidation", {})

    @property
    def redaction(self) -> dict:
        """Typed-placeholder redaction config for writes and all LLM egress.

        Returned raw (no default enabled key) so the shared resolver can fall
        back to the legacy consolidation.redaction.enabled setting.
        """
        return self._config.get("redaction", {})

    @property
    def budget(self) -> dict:
        """Cost governance (F14): top-level on purpose — must NOT live under `llm:`,
        which is passed wholesale into mem0's LLM config validation."""
        return self._config.get("budget", {})

    @property
    def daily_token_limit(self) -> int:
        """Daily chat-token cap summed over all AgentStore-originated LLM calls (UTC day,
        prompt+completion). 0 = unlimited (default)."""
        return int(self.budget.get("daily_token_limit", 0) or 0)

    @property
    def daily_s3_ops_limit(self) -> int:
        """Daily S3 operation cap across all devices (UTC day, soft quota).

        0 = unlimited. Only automatic background work (session backup, consolidation)
        is paused at the limit; interactive memory operations and manual commands stay
        available.
        """
        return max(0, int(self.budget.get("daily_s3_ops_limit", 30000) or 0))

    @property
    def llm_calls_per_minute_limit(self) -> int:
        """Max AgentStore-originated LLM calls per sliding minute (all sessions). 0 = unlimited."""
        return max(0, int(self.budget.get("llm_calls_per_minute_limit", 60) or 0))

    @property
    def llm_calls_per_session_per_minute_limit(self) -> int:
        """Max AgentStore-originated LLM calls per sliding minute per memory session. 0 = unlimited."""
        return max(0, int(self.budget.get("llm_calls_per_session_per_minute_limit", 10) or 0))

    @property
    def daily_s3_bytes_limit(self) -> int:
        """Daily S3 payload-byte cap across all devices (UTC day, soft quota).

        Default 3 GiB. 0 = unlimited. Counts the bytes AgentStore itself moves (payload
        bytes), not the provider bill (which also includes request overhead).
        """
        return max(0, int(self.budget.get("daily_s3_bytes_limit", 3 * 1024**3) or 0))

    @property
    def artifacts(self) -> dict:
        return self._config.get("artifacts", {})

    @property
    def artifact_max_size_bytes(self) -> int:
        """Hard cap per artifact (bytes); default 5GB = S3 single PUT hard limit"""
        return int(self.artifacts.get("max_size_mb", 5120)) * 1024 * 1024

    def build_mem0_config(self) -> dict:
        """Build the config dict for Mem0 Memory.from_config()

        Passes llm/embedder/vector_store from config.yaml straight through to Mem0
        without field-level mapping. No code changes needed when Mem0 adds new providers.

        vector_store.embedding_model_dims is auto-inferred from the embedding model if not configured.
        """
        vector_store_config = dict(self.vector_store)
        provider = vector_store_config.get("provider", "lancedb_s3")
        provider_config = dict(vector_store_config.get(provider, {}))

        # Auto-infer vector dimensions (if not explicitly configured)
        if "embedding_model_dims" not in provider_config:
            provider_config["embedding_model_dims"] = _detect_embedding_dims(self.embedder.get("config", {}))

        # Embedder model name passed to vector store (for _meta.json identity persistence & model-change detection)
        # Only lancedb_s3 provider's consumer config model declares this field; other providers (qdrant etc.)
        # Mem0 built-in config models will fail validation on unknown fields
        embedder_model = self.embedder.get("config", {}).get("model")
        if embedder_model and provider == "lancedb_s3":
            provider_config.setdefault("embedder_model", embedder_model)

        # Storage backend endpoint/AK/SK also passed to vector store provider (needed by S3 backend)
        storage_s3 = self.storage.get("s3", {})
        if storage_s3:
            provider_config.setdefault("endpoint_url", storage_s3.get("endpoint_url"))
            provider_config.setdefault("region_name", storage_s3.get("region"))
            provider_config.setdefault("access_key", storage_s3.get("access_key"))
            provider_config.setdefault("secret_key", storage_s3.get("secret_key"))

        # history.db governance (decision 2026-12-17): mem0 defaults history_db_path to
        # ~/.mem0/history.db -- the system's only local persistent state, invisible to
        # agentstore's own tooling. Relocate it under the agentstore state dir so the
        # exception is governed in one place (doctor/cleanup visibility, removed on
        # uninstall). Data class unchanged: per-node volatile audit (history) +
        # distillation context (messages); loss tolerated by design -- no backup, no
        # merge, no restore. mem0's SQLiteManager does not create parent dirs.
        history_db_path = Path.home() / ".agentstore" / "history.db"
        history_db_path.parent.mkdir(parents=True, exist_ok=True)

        return {
            "llm": self.llm,
            "embedder": self.embedder,
            "vector_store": {
                "provider": provider,
                "config": provider_config,
            },
            "history_db_path": str(history_db_path),
            "version": "v1.1",
        }

    def get_storage_config(self) -> dict:
        """Get object storage config (for storage factory)"""
        storage = self.storage
        backend = storage.get("backend", "local")
        result = {"backend": backend, "storage_path": storage.get("path", "./data")}

        if backend == "s3":
            s3 = storage.get("s3", {})
            # Optional prefix isolation: benchmark/multi-env sharing one bucket, derived data goes to independent
            # prefix, can be deleted wholesale
            prefix = str(s3.get("prefix") or "").strip("/")
            base = f"s3://{s3.get('bucket', 'agentstore-demo')}"
            result["storage_path"] = f"{base}/{prefix}/" if prefix else f"{base}/"
            result.update(
                {
                    "endpoint_url": s3.get("endpoint_url"),
                    "region": s3.get("region"),
                    "access_key": s3.get("access_key"),
                    "secret_key": s3.get("secret_key"),
                }
            )

        return result
