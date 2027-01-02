"""AgentStore memory business logic layer

Responsibility boundaries:
  - Call Mem0 for memory inference and retrieval (memory.add() / memory.search())
  - Write raw sessions to object storage (storage.store())
  - Write artifacts to object storage (storage.store())
  - Store refs in memory metadata for bidirectional traceability (memory -> raw session/artifact)
"""

import asyncio
import hashlib
import json
import logging
import math
import time
import typing
import uuid
from datetime import UTC, datetime

from .mem0_env import configure_mem0_environment

configure_mem0_environment()

from mem0 import Memory  # noqa: E402

from .llm_client import AgentStoreConfig  # noqa: E402
from .models import Artifact, MemoryItem, SearchResult  # noqa: E402
from .redaction import redact, redact_messages, redaction_enabled  # noqa: E402
from .storage.factory import get_file_storage  # noqa: E402
from .usage import BudgetExceeded, current_scope, current_session_id  # noqa: E402

logger = logging.getLogger(__name__)

# Echo pollution guardrail (F3 measured 26% noise): mem0's inference prompt feeds
# semantically-close existing memories to the LLM (the "Existing Memories" section,
# intended for dedup assistance), and the LLM often restates them as new facts--existing
# memories get rephrased and stamped with the current source label. This directive is
# appended to the inference prompt, explicitly restricting that section to dedup only
# and forbidding restatements.
_DEDUP_GUARD_PROMPT = (
    "DEDUPLICATION CONTEXT RULE: The 'Existing Memories' section (if present) is provided ONLY "
    "to help you avoid creating duplicates. NEVER copy, restate, summarize, or paraphrase any "
    "content from existing memories into your output, even when they seem related. Extract facts "
    "STRICTLY from the new messages. If the new messages contain nothing beyond what existing "
    "memories already cover, output an empty memory list."
)

# NOTE (pland #31, 2026-11-15): a soft-signal extraction directive (_SOFT_SIGNAL_PROMPT) was
# tested here and REVERTED after the pre-registered LoCoMo A/B (exp-trait1 vs p4s2) came out
# negative: open-domain @top-20 -4.2pt (needed +5), overall -1.8pt; trait memories inflated
# the pool ~30% and diluted fixed top-k retrieval. See docs/en/developer/benchmark-locomo.md.


def _escape_like_literal(value: str) -> str:
    """Escape Lance LIKE special chars (backslash first, then % and _) for predicates that
    use ESCAPE '\\'. Unescaped `_`/`%` are wildcards: the predicate '"user_id": "test_user"'
    also matched test-user/test%user/testXuser (verified on lancedb 0.41.0, 2026-12-04)."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _payload_like_pred(literals: list[str]) -> str:
    """Build an AND-chained payload_json LIKE predicate from literal JSON fragments
    (json.dumps default separators format, e.g. '"user_id": "X"'). Single source for every
    pushdown predicate (episode/auto_capture recount counts and the paginated list path) so
    count and page results can never diverge (predicate parity, 2026-12-04)."""
    clauses = []
    for lit in literals:
        esc = _escape_like_literal(lit).replace("'", "''")
        clauses.append(f"payload_json LIKE '%{esc}%' ESCAPE '\\'")
    return " AND ".join(clauses)


class MemoryService:
    """AgentStore memory service

    Usage:
        config = AgentStoreConfig("config.yaml")
        service = MemoryService(config)
        await service.init()

        # Write session + infer memories
        await service.add_messages(messages, user_id="u1", session_id="s1")

        # Search memories
        results = await service.search_memory("tech stack", user_id="u1")

        # Save artifact
        await service.save_artifact(content="print(1)", type="code", session_id="s1", user_id="u1")
    """

    def __init__(self, config: AgentStoreConfig):
        self._config = config
        self._memory: Memory | None = None
        self._storage = None
        # Token usage tracker (attached post-init via attach_usage; None → accounting/cap disabled)
        self._usage = None
        # Identity normalization (p3-s5 Part B): all memory/artifact reads/writes
        # normalized to canonical user_id
        self._canonical_user_id = config.canonical_user_id
        # Per-(uid, session) add locks serializing the add_messages critical section
        # (see _get_add_lock)
        self._add_locks: dict[str, asyncio.Lock] = {}
        # Per-uid timestamp of the last exact-hash dedup sweep (throttle, see
        # _exact_hash_dedup_due)
        self._last_exact_hash_dedup: dict[str, float] = {}
        # Per-user exact-text hash set (pool-level dedup index): write-time O(1) lookup
        # replaces the periodic full-table sweep as primary dedup. Saved to S3 as
        # sync/hash_index/{uid}.json with etag-based CAS write (concurrent-safe).
        self._hash_set: dict[str, set[str]] = {}
        self._hash_set_etag: dict[str, str] = {}
        self._redact_enabled = redaction_enabled(config)
        # Episode-count delta hooks (p7 episode counter): in-process callbacks fired with
        # negative deltas when episode-type memories are deleted, letting the consolidation
        # counter track deletions without a full pool scan. Registered by ConsolidationService.
        self._episode_delta_hooks: list = []
        # Auto-capture-count delta hooks (directives gate counter, F1): same pattern as the
        # episode hooks above, fired when auto_capture-type memories are deleted.
        self._auto_capture_delta_hooks: list = []

    def register_episode_delta_hook(self, cb) -> None:
        """Register an in-process callback invoked with episode-count deltas (int, negative
        on deletions). Fired after successful deletes where the deleted memory's metadata
        identifies it as an episode (type == 'episode' and isinstance-str goal, mirroring
        the recount LIKE predicate)."""
        self._episode_delta_hooks.append(cb)

    def register_auto_capture_delta_hook(self, cb) -> None:
        """Register an in-process callback invoked with auto_capture-count deltas (int,
        negative on deletions). Fired after successful deletes where the deleted memory's
        metadata identifies it as an auto_capture (type == 'auto_capture', mirroring the
        recount LIKE predicate)."""
        self._auto_capture_delta_hooks.append(cb)

    def _fire_episode_delta(self, delta: int) -> None:
        for cb in self._episode_delta_hooks:
            try:
                cb(delta)
            except Exception:
                logger.warning("episode delta hook failed (non-fatal)", exc_info=True)

    def _fire_auto_capture_delta(self, delta: int) -> None:
        for cb in self._auto_capture_delta_hooks:
            try:
                cb(delta)
            except Exception:
                logger.warning("auto_capture delta hook failed (non-fatal)", exc_info=True)

    def _is_redaction_enabled(self) -> bool:
        """Lazy-compatible lookup: __new__ test fixtures may not run __init__."""
        if "_redact_enabled" in self.__dict__:
            return bool(self._redact_enabled)
        return redaction_enabled(getattr(self, "_config", None))

    def _redact_text(self, text):
        if not isinstance(text, str) or not self._is_redaction_enabled():
            return text
        redacted, n = redact(text)
        if n:
            logger.info(f"redaction masked {n} sensitive span(s) before memory write")
        return redacted

    def _redact_messages(self, messages):
        if not self._is_redaction_enabled():
            return messages
        redacted, n = redact_messages(messages)
        if n:
            logger.info(f"redaction masked {n} sensitive span(s) before memory write")
        return redacted

    async def _mem0_add(self, add_kwargs: dict) -> dict:
        """Single MemoryService -> mem0 write gateway (redacts copies when enabled)."""
        kwargs = dict(add_kwargs)
        if "messages" in kwargs:
            kwargs["messages"] = self._redact_messages(kwargs["messages"])
        if kwargs.get("metadata") is not None:
            kwargs["metadata"] = self._redact_messages(kwargs["metadata"])
        return await asyncio.to_thread(self._memory.add, **kwargs)

    async def update_memory(self, memory_id: str, text: str | None = None, metadata: dict | None = None):
        """Update a memory, redacting replacement text/metadata before storage."""
        return await asyncio.to_thread(
            self._memory.update,
            memory_id=memory_id,
            text=self._redact_text(text),
            metadata=self._redact_messages(metadata) if metadata is not None else None,
        )

    def attach_usage(self, usage):
        """Attach the shared token-usage tracker and instrument the mem0 LLM so every
        mem0-originated chat call (add infer, batch tagging) is budget-gated, recorded,
        and redacted when enabled."""
        self._usage = usage
        if self._memory is not None:
            from .usage import instrument_mem0_llm

            instrument_mem0_llm(self._memory.llm, usage, redact_enabled=self._is_redaction_enabled())

    def _resolve_user_id(self, user_id: str | None) -> tuple[str, str | None]:
        """Normalize user_id, returning (canonical ID, raw ID)

        Returns None for raw ID when it is empty or already matches the canonical ID
        (no trace needed); when different, returns the raw value for the writer to store
        in metadata.origin_user_id.
        """
        if not user_id or user_id == self._canonical_user_id:
            return self._canonical_user_id, None
        return self._canonical_user_id, user_id

    def _get_add_lock(self, uid: str, session_id: str) -> asyncio.Lock:
        """Per-(uid, session) asyncio lock serializing the add_messages critical section.

        Dict access is race-free here: a single event loop drives all coroutines, so
        get/set between awaits are atomic. Entries are never evicted (one small Lock per
        session; personal-edition session counts make this negligible). Lazily
        initialized via setdefault so tests constructing the service via __new__
        (partial attribute setup, no __init__) still work."""
        key = f"{uid}/{session_id}"
        locks: dict[str, asyncio.Lock] = self.__dict__.setdefault("_add_locks", {})
        lock = locks.get(key)
        if lock is None:
            lock = locks[key] = asyncio.Lock()
        return lock

    def _get_device_id(self) -> str:
        """Device identity for the daily aggregate session suffix (cross-machine
        isolation). Lazily loaded via __dict__ so tests constructing the service via
        __new__ (partial attribute setup, no __init__) still work, and tests can pin a
        deterministic value by assigning svc._device_id directly."""
        did = self.__dict__.get("_device_id")
        if not did:
            from .device_id import load_device_id

            did = self.__dict__["_device_id"] = load_device_id()
        return did

    async def init(self):
        """Initialize Mem0 + storage layer"""
        # Register custom vector store provider
        vector_provider = self._config.vector_store.get("provider", "lancedb_s3")
        if vector_provider == "lancedb_s3":
            from agentstore.vector_stores.lancedb_s3 import register_lancedb_s3

            register_lancedb_s3()
        elif vector_provider == "mobilecloud":
            from agentstore.vector_stores.mobilecloud import register_mobilecloud

            register_mobilecloud()
        elif vector_provider == "aliyun_oss_vectors":
            from agentstore.vector_stores.aliyun_oss_vector import register_aliyun

            register_aliyun()
        # s3_vectors (AWS) is a built-in mem0 provider, no registration needed

        # Initialize Mem0
        mem0_config = self._config.build_mem0_config()

        # Capability boundary startup check (p7 abstraction layer): mismatched
        # dimensions/distance metric fails at startup rather than corrupting index
        from .vector_stores.capabilities import validate_provider_config

        vs_cfg = mem0_config.get("vector_store", {})
        validate_provider_config(
            vector_provider, vs_cfg.get("config", {}), vs_cfg.get("config", {}).get("embedding_model_dims", 0)
        )

        try:
            # fastembed bootstrap: pin cache to a persistent home dir + ModelScope
            # fallback download when huggingface.co is unreachable (no-op otherwise)
            embedder_cfg = mem0_config.get("embedder") or {}
            if embedder_cfg.get("provider") == "fastembed":
                from .fastembed_bootstrap import ensure_fastembed_model

                ensure_fastembed_model(embedder_cfg.get("config") or {})
            self._memory = Memory.from_config(mem0_config)
        except ImportError as e:
            emb_provider = self._config.embedder.get("provider") or ""
            if emb_provider == "fastembed" and "fastembed" in str(e).lower():
                # Error gives only cause and doc anchor; specific solutions (pip extra /
                # package swap / Ollama / HF mirror, etc.) are maintained in the user
                # manual FAQ to avoid stale code-side solutions or regional presets
                raise RuntimeError(
                    "Embedder is configured as fastembed but the current installation does not include it "
                    "(legacy portable package or pip track missing extra). "
                    "See user manual FAQ (docs/en/user/manual.md) for solutions."
                ) from e
            raise

        # Initialize object storage
        storage_config = self._config.get_storage_config()
        self._storage = get_file_storage(**storage_config)

        # Embedder identity guardrail (service layer, all backends unified; vector bucket
        # backend mismatch -> error--writing to wrong space costs index rebuild batch cost;
        # lancedb_s3 has a separate legacy internal meta layer that does not conflict)
        if self._is_redaction_enabled():
            from .usage import instrument_mem0_llm

            instrument_mem0_llm(self._memory.llm, None, redact_enabled=True)

        await self._sync_embedder_identity(vector_provider, mem0_config)

        logger.info("MemoryService initialized")

    async def _sync_embedder_identity(self, provider: str, mem0_config: dict):
        """Read/write embedder identity to object storage vectors/_meta.json (keyed by backend)

        Model/dimensions mismatch under the same backend key:
        vector bucket backend -> ValueError startup failure;
        non-vector bucket backend -> warning (matches lancedb_s3 internal meta behavior).
        Switching backends (different provider key) does not conflict--each backend's
        data sets are naturally disjoint.
        """
        vs_cfg = mem0_config.get("vector_store", {}).get("config", {})
        current = {
            "embedder_model": (mem0_config.get("embedder", {}).get("config", {}).get("model") or "unknown"),
            "embedding_dims": vs_cfg.get("embedding_model_dims", 0),
        }
        path = "vectors/_meta.json"
        meta: dict = {}
        try:
            async with self._storage.open(path) as f:
                meta = json.loads(f.read().decode("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            meta = {}
        backends = meta.setdefault("backends", {})
        recorded = backends.get(provider)
        if recorded is None:
            backends[provider] = {**current, "updated_at": time.time()}
            await self._storage.store(path, json.dumps(meta, ensure_ascii=False, indent=2), overwrite=True)
            return
        mismatch = (
            recorded.get("embedder_model") != current["embedder_model"]
            or recorded.get("embedding_dims") != current["embedding_dims"]
        )
        if not mismatch:
            return
        msg = (
            f"Embedder identity mismatch for backend {provider}: bucket records "
            f"{recorded.get('embedder_model')}/{recorded.get('embedding_dims')}d, "
            f"current config {current['embedder_model']}/{current['embedding_dims']}d -- "
            f"vector space incompatible, retrieval will fail (see manual section 4.8 for migration/rebuild)"
        )
        from .vector_stores.capabilities import PROVIDER_CAPABILITIES

        if PROVIDER_CAPABILITIES.get(provider, {}).get("vector_bucket"):
            raise ValueError(msg)
        logger.warning(msg)

    async def close(self):
        """Close resources"""
        pass

    # ------------------------------------------------------------------
    # Migration gate (p7: block writes when migration lock / old-backend
    # tombstone exists, 60s TTL cache, reads unblocked)
    # ------------------------------------------------------------------

    async def _check_migration_gate(self):
        now = time.time()
        cache = getattr(self, "_gate_cache", None)
        if cache and now - cache[0] < 60:
            reason = cache[1]
        else:
            from .migrate_service import MigrateService, provider_location

            vs = self._config.vector_store
            cur_provider = vs.get("provider", "lancedb_s3")
            reason = await MigrateService(self._config, self._storage).check_gate(
                cur_provider, provider_location(cur_provider, vs.get(cur_provider, {}))
            )
            self._gate_cache = (now, reason)
        if reason:
            raise RuntimeError(reason)

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    async def session_app_id(self, user_id: str, session_id: str) -> str | None:
        """Reverse-lookup a session's project scope: meta.json directory -> git-resolved app_id.

        Returns None when the session has no meta/directory (never raises).
        """
        from agentstore.project_id import resolve_app_id

        uid, _ = self._resolve_user_id(user_id)
        try:
            async with self._storage.open(f"recall/{uid}/{session_id}/meta.json") as f:
                meta = json.loads(f.read().decode("utf-8"))
        except Exception:
            return None
        directory = (meta or {}).get("directory") or ""
        return resolve_app_id(directory) if directory else None

    @staticmethod
    def inject_app_id_filter(filters: dict | None, app_id: str) -> dict:
        """Add an app_id clause to mem0 filters unless one is already present
        (explicit caller filters always win)."""
        result = dict(filters or {})
        if "app_id" in result:
            return result
        for key in ("AND", "and"):
            clauses = result.get(key)
            if isinstance(clauses, list):
                if any(isinstance(c, dict) and "app_id" in c for c in clauses):
                    return result
                result[key] = [*clauses, {"app_id": app_id}]
                return result
        result["AND"] = [{"app_id": app_id}]
        return result

    async def add_messages(
        self,
        messages: list[dict],
        user_id: str,
        session_id: str | None = None,
        infer: bool = True,
        app_id: str | None = None,
        agent_id: str | None = None,
        run_id: str | None = None,
        timestamp: int | None = None,
        tags: list[str] | None = None,
        request_metadata: dict | None = None,
        session_created_at: float | None = None,
        session_updated_at: float | None = None,
    ) -> dict:
        """Write session messages + infer memories

        Flow:
        1. Raw session written to object storage (recall/{user_id}/{session_id}/)
        2. Call Mem0 to infer memories (when infer=True)
        3. Memory metadata stores refs pointing to raw session; type system tag
           defaults to memory; tags are manually specified (union with infer
           auto-tags, manual never overwritten)

        Returns: {"memories_created": N, "session_path": str}
        """
        if not session_id:
            # Bare writes (no session_id specified) are grouped into a daily aggregate
            # session: previously each add produced a session-{ts}-{uuid8} single-message
            # garbage session polluting the session list (2026-11-04 replay incident
            # evidence, 22 wrapper sessions flooded the list). Explicit session_id write
            # paths (plugin/importer/sync) are unaffected.
            # The device_id suffix isolates the aggregate session per machine: bare adds
            # from two machines sharing one bucket would otherwise race on the same
            # session objects (the per-session add lock is in-process only). Accepted
            # residual: two server processes on the SAME machine sharing one bucket
            # prefix still share the session (deployments isolate via bucket prefix).
            session_id = f"manual-adds-{time.strftime('%Y%m%d')}-{self._get_device_id()}"

        await self._check_migration_gate()  # Block writes when migration lock/tombstone present (p7)

        # Identity normalization: storage uses canonical ID, raw input preserved as trace
        uid, origin = self._resolve_user_id(user_id)

        # Per-session write lock: the merge -> delta -> infer -> checkpoint-advance
        # critical section must be atomic per (uid, session). Concurrent bare adds fold
        # into the shared daily aggregate session (manual-adds-<date>-<device>) and previously
        # raced here: a request reading messages.json after a peer's store but the
        # checkpoint before the peer's advance sent the peer's messages to mem0 as its
        # own delta, writing the peer's facts into this request's namespace (2026-11-24
        # lme-48q cross-contamination incident); checkpoint overshoot also silently
        # skipped undistilled messages. Different sessions still run fully concurrently.
        session_token = current_session_id.set(session_id)
        try:
            async with self._get_add_lock(uid, session_id):
                return await self._add_messages_inner(
                    messages=messages,
                    uid=uid,
                    origin=origin,
                    session_id=session_id,
                    infer=infer,
                    app_id=app_id,
                    agent_id=agent_id,
                    run_id=run_id,
                    timestamp=timestamp,
                    tags=tags,
                    request_metadata=request_metadata,
                    session_created_at=session_created_at,
                    session_updated_at=session_updated_at,
                )
        finally:
            current_session_id.reset(session_token)

    async def _add_messages_inner(
        self,
        messages: list[dict],
        uid: str,
        origin: str | None,
        session_id: str,
        infer: bool = True,
        app_id: str | None = None,
        agent_id: str | None = None,
        run_id: str | None = None,
        timestamp: int | None = None,
        tags: list[str] | None = None,
        request_metadata: dict | None = None,
        session_created_at: float | None = None,
        session_updated_at: float | None = None,
    ) -> dict:
        """Inner body of add_messages, executed under the per-session add lock."""

        # 1. Raw session written to object storage (merge, not overwrite: multiple writes
        # to the same session are the normal pattern for importer shards / plugin appends--
        # previously overwrite caused multi-shard session recall to lose all but the last
        # shard, breaking archive completeness. Trailing duplicate shards are idempotent-
        # skipped: import retries do not produce duplicate messages)
        session_path = f"recall/{uid}/{session_id}"
        existing_msgs: list[dict] = []
        try:
            async with self._storage.open(f"{session_path}/messages.json") as f:
                existing_msgs = json.loads(f.read().decode("utf-8")).get("messages", [])
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        if existing_msgs and len(existing_msgs) >= len(messages) and existing_msgs[-len(messages) :] == messages:
            merged_msgs = existing_msgs  # Same trailing segment: retry idempotent skip
        else:
            merged_msgs = existing_msgs + messages
        session_data = json.dumps(
            {
                "messages": merged_msgs,
                "session_id": session_id,
                "user_id": uid,
                "timestamp": time.time(),
                **({"directory": request_metadata["directory"]} if (request_metadata or {}).get("directory") else {}),
            },
            ensure_ascii=False,
        )
        s3_path = await self._storage.store(f"{session_path}/messages.json", session_data, overwrite=True)

        # 1.5 Session metadata (meta.json): title/created_at anchored on first write,
        # never overwritten (session identity from first user message); message_count/
        # updated_at refreshed on every write.
        # Historical import can pass session_created_at/session_updated_at (source-side
        # real timestamps) to avoid recording import time as session creation time
        try:
            meta_path = f"{session_path}/meta.json"
            existing_title = ""
            existing_created: float | None = None
            existing_updated: float | None = None
            existing_agent: str | None = None
            existing_directory: str | None = None
            try:
                async with self._storage.open(meta_path) as mf:
                    existing_meta = json.loads(mf.read().decode("utf-8"))
                    existing_title = existing_meta.get("title", "")
                    existing_created = existing_meta.get("created_at")
                    existing_updated = existing_meta.get("updated_at")
                    existing_agent = existing_meta.get("agent")
                    existing_directory = existing_meta.get("directory")
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            title = existing_title
            if not title:
                for m in merged_msgs:
                    if m.get("role") == "user":
                        title = m.get("content", "")[:120]
                        break
            now = time.time()
            new_updated = session_updated_at if session_updated_at is not None else now
            if existing_updated is not None and existing_updated > new_updated:
                new_updated = existing_updated  # Later timestamp already exists (sync wrote first), don't roll back
            # Agent dimension (pland #37): which host agent produced this session
            # (opencode | zl | ...; plugin writes its .agentstore-agent marker into
            # metadata.source). First-write anchored like title: an already-known agent
            # is never overwritten — neither by None (importer/sync paths may not carry
            # source) nor by a different value (late writes, e.g. compaction summaries,
            # must not re-attribute the session).
            agent = existing_agent or (request_metadata or {}).get("source")
            # Working directory: first-write anchored like agent — enables server-side
            # project-scope reverse lookup (session_app_id) for W5c
            directory = existing_directory or (request_metadata or {}).get("directory")
            meta = json.dumps(
                {
                    "title": title,
                    "message_count": len(merged_msgs),
                    "created_at": (
                        existing_created
                        if existing_created is not None
                        else (session_created_at if session_created_at is not None else now)
                    ),
                    "updated_at": new_updated,
                    "agent": agent,
                    "directory": directory,
                },
                ensure_ascii=False,
            )
            await self._storage.store(meta_path, meta, overwrite=True)
        except Exception as e:
            logger.warning(f"Session meta write failed (non-fatal): {e}")

        # 1.6 Sync cursor enroll (pland #38): agent-sourced sessions (imports/plugin
        # capture) become visible to consolidation's _pending_sessions scan.
        # Enroll-on-absence: entries owned by sync_service are authoritative and left
        # untouched; updated anchors to the source-side real timestamp when given.
        if (request_metadata or {}).get("source"):
            try:
                cursor_path = "sync/cursor.json"
                try:
                    async with self._storage.open(cursor_path) as cf:
                        cursor = json.loads(cf.read().decode("utf-8"))
                except (FileNotFoundError, json.JSONDecodeError):
                    cursor = {}
                if session_id not in cursor:
                    base_ts = session_updated_at or session_created_at or time.time()
                    updated_ms = int(base_ts * 1000) if base_ts < 1e12 else int(base_ts)
                    cursor[session_id] = {
                        "updated": updated_ms,
                        "directory": (request_metadata or {}).get("directory") or "",
                        "messages": len(merged_msgs),
                    }
                    await self._storage.store(cursor_path, json.dumps(cursor, ensure_ascii=False), overwrite=True)
            except Exception as e:
                logger.warning(f"Sync cursor enroll failed (non-fatal): {e}")

        # 2. Call Mem0 to write memories (infer=False stores verbatim, skipping LLM inference)
        # Internal keys (session_id/refs) are authoritatively generated by the service
        # layer; request metadata must not override them.
        # Request metadata may override defaults (source/type) and attach extra fields
        # (confidence/files/branch/path and other plugin-passthrough fields).
        metadata = {
            "session_id": session_id,
            "refs": [s3_path],
            "source": "agentstore",
            "type": "memory",  # System single-value tag: conversation path default (knowledge/episode/rule etc. overridden by dedicated paths)
        }
        if request_metadata:
            for k, v in request_metadata.items():
                if k not in ("session_id", "refs"):
                    metadata[k] = v
        if tags:
            metadata["tags"] = [str(t).strip()[:12] for t in tags if str(t).strip()]
        if origin:
            metadata["origin_user_id"] = origin
        # Mem0 project dimension: app_id stored in metadata (Mem0 treats metadata as the
        # vector record payload wholesale; custom keys become filterable top-level fields;
        # Mem0 OSS add does not accept app_id as a keyword argument)
        if app_id:
            metadata["app_id"] = app_id
        add_kwargs: dict = {
            "messages": messages,
            "user_id": uid,
            "infer": infer,
            "metadata": metadata,
        }
        if agent_id:
            add_kwargs["agent_id"] = agent_id
        if run_id:
            add_kwargs["run_id"] = run_id
        if infer:
            # Echo pollution guardrail: Existing Memories section for dedup only, never restate
            # (see _DEDUP_GUARD_PROMPT).
            guard = _DEDUP_GUARD_PROMPT
            if timestamp is not None:
                # Temporal grounding: when replaying historical sessions, Mem0 OSS
                # inference anchors relative times to today's system date (date drift);
                # its add() timestamp parameter is platform-edition only (OSS rejects it).
                # Append a custom directive via the public prompt parameter to anchor
                # observation date to the message recording date.
                obs_date = datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")
                guard += (
                    f"\nTEMPORAL GROUNDING OVERRIDE: The new messages were recorded on "
                    f"{obs_date}. Treat that date as the present moment ('today') when "
                    f"resolving relative time expressions such as 'yesterday', 'last "
                    f"week' or 'next Friday'. Never ground them to the actual current date."
                )
            add_kwargs["prompt"] = guard

        # 2a. Incremental add (p-cost1): the checkpoint records how many merged messages
        # are accounted for (distilled by mem0 OR stored verbatim). infer=true sends only
        # the unaccounted tail; infer=false writes also advance the checkpoint so verbatim
        # messages (artifact events, remember-flow) are never re-distilled on a later
        # infer=true call. Checkpoint loss degrades to legacy behavior (send the caller's
        # batch as-is) -- never data loss.
        checkpoint_path = f"{session_path}/.add_checkpoint.json"
        if infer:
            last_count = 0
            try:
                async with self._storage.open(checkpoint_path) as f:
                    last_count = json.loads(f.read().decode("utf-8")).get("merged_message_count", 0)
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            total = len(merged_msgs)
            if total <= last_count:
                logger.debug(f"Incremental add: session {session_id} all {total} messages already inferred, skip LLM")
                return {
                    "memories_created": 0,
                    "duplicates_removed": 0,
                    "results": [],
                    "session_path": s3_path,
                    "session_id": session_id,
                    "skipped": True,
                }
            if last_count:
                logger.debug(f"Incremental add: session {session_id} sending {total - last_count}/{total} new messages")
                add_kwargs["messages"] = merged_msgs[last_count:]

        try:
            result = await self._mem0_add(add_kwargs)
        except BudgetExceeded as e:
            logger.warning(f"add_messages infer skipped (budget): {e}")
            return {
                "memories_created": 0,
                "duplicates_removed": 0,
                "results": [],
                "session_path": s3_path,
                "budget_exceeded": True,
            }
        created = [{"id": r.get("id"), "memory": r.get("memory", "")} for r in result.get("results", []) if r.get("id")]

        # Write-time hash-set dedup (A2): add new hashes to the pool-level index before
        # advancing the checkpoint. Managed types (task/rule/episode) self-dedup and are
        # excluded. Hash set is CAS-persisted to S3 before the checkpoint write so a
        # mid-crash restart never misses newly created hashes.
        if created and (metadata.get("type") or "memory") not in self._MANAGED_TYPES:
            hset = self._hash_set.get(uid)
            if hset is None:
                await self._load_hash_set(uid)
                hset = self._hash_set[uid]
            for item in created:
                h = hashlib.md5(item["memory"].encode()).hexdigest()
                hset.add(h)
            await self._save_hash_set(uid)

        if checkpoint_path:
            try:
                cp = json.dumps(
                    {"merged_message_count": len(merged_msgs), "updated_at": time.time()}, ensure_ascii=False
                )
                await self._storage.store(checkpoint_path, cp, overwrite=True)
            except Exception as e:
                logger.warning(f"Incremental add checkpoint write failed (non-fatal): {e}")

        ac_created = len(created) if metadata.get("type") == "auto_capture" else 0
        if ac_created:
            self._fire_auto_capture_delta(ac_created)

        duplicates_removed = 0
        if created:
            if self._exact_hash_dedup_due(uid):
                duplicates_removed = await self._dedup_exact_hash(uid)
            else:
                logger.debug(f"Exact-hash dedup skipped (throttled, uid={uid})")

        # Auto-tagging (infer path only; after dedup to avoid tagging already-deleted
        # duplicates; union with manual tags, manual never overwritten; LLM failure
        # degrades to no tags)
        if created and infer:
            auto_tags = await self._suggest_tags([c["memory"] for c in created])
            for c, auto in zip(created, auto_tags):
                merged = sorted(set(tags or []) | set(auto))
                if merged:
                    try:
                        await self.update_memory(c["id"], metadata={"tags": merged})
                        c["tags"] = merged
                    except Exception:  # Boundary cases like duplicate already sweep-deleted, skip that entry
                        continue

        return {
            "memories_created": len(created),
            "duplicates_removed": duplicates_removed,
            "results": created,
            "session_path": s3_path,
            "session_id": session_id,
        }

    # Managed types (F7/#20a): each has its own lifecycle owner (tasks pass generational
    # write, rules generational write + gc, episodes fingerprint idempotent). The generic
    # exact-hash sweep must not touch these--otherwise keeping oldest / deleting newest
    # would break card references recorded in state (caused task_id dangling 404,
    # gc false-orphan reports).
    _MANAGED_TYPES = frozenset({"task", "rule", "episode"})

    def _exact_hash_dedup_due(self, uid: str) -> bool:
        """Throttle gate for the post-write full-table sweep (F2 2026-12-05).

        getattr-based so objects built via __new__ in tests work without __init__.
        """
        interval = float(getattr(self._config, "exact_hash_dedup_interval_seconds", 86400))
        if interval <= 0:
            return True
        state = getattr(self, "_last_exact_hash_dedup", None)
        if state is None:
            state = self._last_exact_hash_dedup = {}
        now = time.time()
        if now - state.get(uid, 0.0) < interval:
            return False
        state[uid] = now
        return True

    async def _dedup_exact_hash(self, uid: str) -> int:
        """Identical-text memories (same payload hash): keep earliest, delete rest; return deletion count"""
        results = await self._list_pool_records(uid)
        by_hash: dict[str, list] = {}
        for r in results:
            h = r.get("hash") or (r.get("metadata") or {}).get("hash")
            if h:
                by_hash.setdefault(h, []).append(r)
        removed = 0
        for group in by_hash.values():
            if len(group) < 2:
                continue
            if any((r.get("metadata") or {}).get("type") in self._MANAGED_TYPES for r in group):
                logger.debug(
                    f"Exact-text dedup skipped managed-type group ({len(group)} entries, hash={group[0].get('hash', '')[:8]})"
                )
                continue
            # created_at ascending, keep earliest (ISO strings lexicographically sortable; None fallback at tail =
            # deleted later)
            group.sort(key=lambda r: (r.get("created_at") is None, r.get("created_at") or ""))
            for dup in group[1:]:
                # Idempotent delete: a concurrent sweep (parallel importers) may have
                # already removed this dup — mem0 raises ValueError("not found"), which
                # must not 500 the whole add request (2026-11-19 concurrent-import incident)
                await self.delete_memory(dup.get("id"))
                removed += 1
        if removed:
            logger.info(f"Exact-text dedup: removed {removed} duplicates (uid={uid})")
        return removed

    # ------------------------------------------------------------------
    # Hash-set index (write-time dedup, A2): O(1) in-memory hash lookup
    # replaces the periodic full-table sweep as primary dedup. The hash
    # set is persisted to S3 (sync/hash_index/{uid}.json) and CAS-written
    # (put_if_match with etag) so add_messages and consolidation can run
    # concurrently without hash loss. Bootstrap builds the index from the
    # existing pool on first access.
    # ------------------------------------------------------------------

    def _hash_index_path(self, uid: str) -> str:
        return f"sync/hash_index/{uid}.json"

    async def _load_hash_set(self, uid: str):
        path = self._hash_index_path(uid)
        try:
            content, etag = await self._storage.read_with_etag(path)
            self._hash_set[uid] = set(json.loads(content))
            self._hash_set_etag[uid] = etag
        except FileNotFoundError:
            records = await self._list_pool_records(uid)
            hashes = {r["hash"] for r in records if r.get("hash")}
            self._hash_set[uid] = hashes
            try:
                await self._storage.store(path, json.dumps(sorted(hashes)), overwrite=False)
                self._hash_set_etag[uid] = await self._storage.head_etag(path)
            except FileExistsError:
                content, etag = await self._storage.read_with_etag(path)
                self._hash_set[uid] = set(json.loads(content))
                self._hash_set_etag[uid] = etag

    async def _save_hash_set(self, uid: str):
        path = self._hash_index_path(uid)
        hashes = self._hash_set.get(uid)
        if hashes is None:
            return
        data = json.dumps(sorted(hashes))
        etag = self._hash_set_etag.get(uid, "")
        while True:
            ok, new_etag = await self._storage.put_if_match(path, data, etag)
            if ok:
                self._hash_set_etag[uid] = new_etag
                return
            content, etag = await self._storage.read_with_etag(path)
            remote = set(json.loads(content))
            self._hash_set[uid] |= remote
            self._hash_set_etag[uid] = etag
            data = json.dumps(sorted(self._hash_set[uid]))

    # ------------------------------------------------------------------
    # Topic tags: batch post-hoc tagging + vocabulary accumulation
    # ------------------------------------------------------------------

    _TAG_VOCAB_SEED = [
        "agentstore",
        "opencode",
        "memory-system",
        "knowledge-base",
        "embedding",
        "retrieval-recall",
        "packaging-release",
        "network-proxy",
        "environment-issues",
        "prompt-engineering",
        "security-research",
        "patent",
        "cs146s",
        "ceph",
        "debugging-troubleshooting",
        "design-decisions",
        "performance-optimization",
        "testing-verification",
        "documentation",
        "configuration-management",
    ]

    async def _load_tag_vocab(self) -> list[str]:
        """Vocabulary = seed + bucket accumulation (config/tags-vocabulary.json, best-effort)"""
        try:
            async with self._storage.open("config/tags-vocabulary.json") as f:
                stored = json.loads(f.read().decode("utf-8"))
            if isinstance(stored, list):
                return sorted({*self._TAG_VOCAB_SEED, *(str(t) for t in stored)})
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        return list(self._TAG_VOCAB_SEED)

    async def _save_tag_vocab(self, base: list[str], auto_tags: list[list[str]]):
        """Write back new tags to vocabulary (cap 200 to prevent unbounded growth; silent on failure)"""
        try:
            vocab = sorted({*base, *(t for tags in auto_tags for t in tags)})[:200]
            await self._storage.store(
                "config/tags-vocabulary.json", json.dumps(vocab, ensure_ascii=False, indent=2), overwrite=True
            )
        except Exception:
            pass

    async def _suggest_tags(self, texts: list[str]) -> list[list[str]]:
        """Batch post-hoc tagging: 1 LLM call per batch (not per item); degrades to no tags on failure (no error)

        Returns a tag array equal in length to texts; each entry degrades to empty on LLM output error.
        """
        if not texts:
            return []
        try:
            current_scope.set("tags")  # usage attribution (instrumented mem0 LLM reads this)
            vocab = await self._load_tag_vocab()
            if self._is_redaction_enabled():
                redacted_texts = []
                masked = 0
                for text in texts:
                    redacted, n = redact(text)
                    redacted_texts.append(redacted)
                    masked += n
                if masked:
                    logger.info(f"redaction masked {masked} sensitive span(s) before LLM tagging call")
                texts = redacted_texts
            numbered = "\n".join(f"{i + 1}. {t[:300]}" for i, t in enumerate(texts))
            prompt = (
                "Extract 1-3 topic tags for each text below (short domain terms, no more than 12 characters each). "
                f"Prefer from vocabulary: [{', '.join(vocab)}]; coin new ones when vocabulary is insufficient. "
                'Output only JSON: {"tags": [["tagA","tagB"], ...]}, array length must match text count.\n\n'
                f"{numbered}"
            )
            resp = await asyncio.to_thread(
                self._memory.llm.generate_response,
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"},
            )
            raw = resp.strip()
            if raw.startswith("```"):
                raw = raw.strip("`").removeprefix("json").strip()
            data = json.loads(raw)
            tags = data.get("tags", [])
            if not isinstance(tags, list) or len(tags) != len(texts):
                return [[] for _ in texts]
            out = []
            for item in tags:
                if isinstance(item, list):
                    out.append([str(t).strip()[:12] for t in item if str(t).strip()][:3])
                else:
                    out.append([])
            await self._save_tag_vocab(vocab, out)
            return out
        except Exception as e:
            logger.warning(f"Batch tagging failed (degraded, no tags): {e}")
            return [[] for _ in texts]

    # ------------------------------------------------------------------
    # Memory search
    # ------------------------------------------------------------------

    async def search_memory(
        self,
        query: str,
        user_id: str,
        top_k: int = 10,
        filters: dict | None = None,
        search_mode: str | None = None,
        bm25_k: float = 1.5,
        include_profiles: bool | None = None,
    ) -> SearchResult:
        """Semantic search for memories

        Calls Mem0 search(), returns a list of memories with refs.
        search_mode: None=hybrid (default), "keyword"=pure BM25 keyword search.
        BM25 is only available on lancedb_s3 backend; falls back to None (=hybrid) when unavailable.
        include_profiles: per-call override for the phase-2 profile channel
        (None = follow config memory.include_profiles).
        """
        # Identity normalization: read path always filters by canonical ID
        uid, _ = self._resolve_user_id(user_id)

        # Mem0 library requires flat user_id/agent_id/run_id at the top level of
        # filters; nested AND/OR user_id clauses are not recognized. Flat + nested
        # coexist with AND semantics, so we just add. Strip all nested user_id clauses:
        # flat uid already covers identity normalization (single-user namespace),
        # wildcard "*" under OSS mem0 + lancedb client filtering gets literal-matched
        # resulting in 0 global results (plugin global-recall path
        # {OR:[{user_id:"*"}]} is this pattern, p6 tested).
        search_filters = dict(filters) if filters else {}
        for key in ("AND", "OR", "and", "or"):
            clauses = search_filters.get(key)
            if isinstance(clauses, list):
                cleaned = [c for c in clauses if not (isinstance(c, dict) and set(c.keys()) == {"user_id"})]
                if cleaned:
                    search_filters[key] = cleaned
                else:
                    del search_filters[key]
        search_filters["user_id"] = uid

        # BM25 keyword search path (bypass Mem0 hybrid, directly call vector store keyword_search)
        if search_mode == "keyword":
            vs = getattr(self._memory, "vector_store", None)
            if not vs or not hasattr(vs, "keyword_search"):
                logger.warning("keyword_search unavailable, falling back to hybrid search")
                search_mode = None
            else:
                flat_filters = {}
                for k, v in search_filters.items():
                    if k not in ("AND", "OR") and isinstance(v, (str, int, float, bool)):
                        flat_filters[k] = v
                # Flatten nested AND clauses: {AND: [{type: "episode"}]} -> {type: "episode"}
                # keyword_search AND-aggregates flat_filters; flattening is semantically equivalent
                for key in ("AND", "and"):
                    clauses = search_filters.get(key)
                    if isinstance(clauses, list):
                        for c in clauses:
                            if isinstance(c, dict):
                                flat_filters.update(c)
                try:
                    raw = await asyncio.to_thread(
                        vs.keyword_search, query=query, top_k=top_k, filters=flat_filters or None
                    )
                except Exception as e:
                    logger.warning(f"keyword_search exception, falling back to hybrid: {e}")
                    raw = None
                if raw is None:
                    search_mode = None
                else:
                    items = []
                    for r in raw:
                        payload = r.payload if hasattr(r, "payload") else {}
                        score_raw = r.score if r.score is not None else 0.0
                        score_norm = 1.0 / (1.0 + math.exp(-score_raw / bm25_k))
                        items.append(
                            MemoryItem(
                                id=r.id or "",
                                memory=payload.get("data", ""),
                                user_id=uid,
                                score=score_norm,
                                metadata=payload,
                                refs=payload.get("refs", []),
                            )
                        )
                    deduped: dict[str, MemoryItem] = {}
                    for item in items:
                        h = hashlib.md5(item.memory.encode("utf-8")).hexdigest()
                        if h not in deduped or (item.score or 0) > (deduped[h].score or 0):
                            deduped[h] = item
                    items = list(deduped.values())
                    return SearchResult(results=items, total=len(items))

        results = await asyncio.to_thread(
            self._memory.search,
            query=query,
            filters=search_filters,
            top_k=top_k,
        )

        items = []
        for r in results.get("results", []):
            items.append(
                MemoryItem(
                    id=r.get("id", ""),
                    memory=r.get("memory", ""),
                    user_id=uid,
                    score=r.get("score"),
                    metadata=r.get("metadata", {}),
                    refs=r.get("metadata", {}).get("refs", []),
                    # Carry the timestamp through (mem0 returns it top-level): the
                    # plugin's injection lines render a relative-age tag from it
                    # (2026-12-17 todo F; hybrid path already nests it in metadata).
                    created_at=r.get("created_at"),
                )
            )

        # Read-side dedup (defense against existing duplicates: write-side sweep only
        # cleans add_messages path; historical duplicates and knowledge cross-document
        # identical text may still hit--same hash keeps highest score)
        deduped: dict[str, MemoryItem] = {}
        for item, raw in zip(items, results.get("results", [])):
            h = raw.get("hash") or hashlib.md5(item.memory.encode("utf-8")).hexdigest()
            if h not in deduped or (item.score or 0) > (deduped[h].score or 0):
                deduped[h] = item
        items = list(deduped.values())

        # Phase-2 retrieval bucketing (pland #34): persona profile pages ride in a SEPARATE
        # channel appended AFTER the fact top-k — never competing with facts for rank
        # (phase-1 lesson, exp-trait1 NEGATIVE: same-pool trait injection dilutes retrieval).
        use_profiles = self._config.include_profiles if include_profiles is None else include_profiles
        if use_profiles:
            # Bucketing is symmetric: profile/candidate pages must ALSO leave the fact channel —
            # otherwise a page occupying a fact slot re-introduces the dilution the channel
            # exists to prevent, and the same page could appear twice (fact slot + append).
            items = [i for i in items if (i.metadata or {}).get("type") not in ("profile", "candidate")]
            items = await self._append_profiles(query, uid, items, search_filters)

        return SearchResult(results=items, total=len(items))

    async def _append_profiles(
        self, query: str, uid: str, items: list[MemoryItem], base_filters: dict | None = None
    ) -> list[MemoryItem]:
        """Append type=profile pages (top-m, char-capped) after facts; failures never
        degrade the fact channel. Candidates (type=candidate) are deliberately excluded.
        The caller's app_id scope (e.g. benchmark per-conversation namespaces via the shim)
        is inherited — a conversation's question must not pull another conversation's
        persona page (smoke 2026-11-16: unscoped channel leaked conv9's page into conv0)."""
        profile_clauses: list[dict] = [{"type": "profile"}]
        scope = (base_filters or {}).get("app_id")
        if not scope:
            for clause in (base_filters or {}).get("AND") or []:
                if isinstance(clause, dict) and set(clause.keys()) == {"app_id"}:
                    scope = clause["app_id"]
                    break
        if scope:
            profile_clauses.append({"app_id": scope})
        try:
            results = await asyncio.to_thread(
                self._memory.search,
                query=query,
                filters={"user_id": uid, "AND": profile_clauses},
                top_k=self._config.profiles_top_m,
            )
        except Exception as e:
            logger.warning(f"profile channel search failed (facts unaffected): {e}")
            return items
        budget = self._config.profiles_max_chars
        present = {i.id for i in items}
        # Score pinning: re-sorting consumers (the LoCoMo harness sorts by score and cuts at
        # top-200) would otherwise drop a weakly-matching profile below the fact tail —
        # silently disabling the channel for exactly the soft-signal questions it exists for
        # (observed 2026-11-16: Caroline's 0.445-ranked profile fell to #201/202). The design
        # intent is guaranteed presence within budget, so appended pages are pinned just below
        # the top fact score. Display order is unaffected (the harness presents chronologically).
        pin_score = max((i.score or 0.0) for i in items) - 1e-9 if items else 1.0
        for r in results.get("results", []):
            if r.get("id") in present:
                continue  # already served by the fact channel (safety net; symmetric exclusion should prevent this)
            text = r.get("memory", "")
            if not text or budget <= 0:
                continue
            # Over-budget pages are TRUNCATED, never skipped — skipping silently empties the
            # channel (smoke 2026-11-16: 2300-char pages vs 1500 budget -> zero injection).
            if len(text) > budget:
                text = text[: budget - 2].rstrip() + " …"
            items.append(
                MemoryItem(
                    id=r.get("id", ""),
                    memory=text,
                    user_id=uid,
                    score=pin_score,
                    metadata=r.get("metadata", {}),
                    refs=r.get("metadata", {}).get("refs", []),
                )
            )
            budget -= len(text)
        return items

    # ------------------------------------------------------------------
    # Memory CRUD
    # ------------------------------------------------------------------

    async def get_all_memories(self, user_id: str) -> SearchResult:
        """List all user memories (top_k defaults to 10000, see config memory.list_top_k)

        Returns in created_at ascending order: newest at tail, CLI output's last line
        is the latest memory.
        """
        uid, _ = self._resolve_user_id(user_id)
        results = await self._list_pool_records(uid)
        items = []
        for r in results:
            items.append(
                MemoryItem(
                    id=r.get("id", ""),
                    memory=r.get("memory", ""),
                    user_id=uid,
                    metadata=r.get("metadata", {}),
                    refs=r.get("metadata", {}).get("refs", []),
                    created_at=r.get("created_at"),
                )
            )
        # ISO8601 strings are lexicographically sortable; entries without created_at fallback to tail
        items.sort(key=lambda m: (m.created_at is None, m.created_at or ""))
        return SearchResult(results=items, total=len(items))

    async def delete_memory(self, memory_id: str):
        """Delete a specific memory (idempotent: target not found is treated as success)

        mem0 delete raises "Memory with id ... not found" for nonexistent ids; all
        caller semantics are "ensure this row does not exist" (task card convergence/
        rule generational write/episode re-inference), so swallow not-found, re-raise
        other exceptions as-is.

        Episode-counter hook: pre-delete metadata probe (one point-read on a rare write
        path) so the consolidation counter can subtract episode deletions (including
        delete_session cascades and episode re-inference replace) without a full scan.
        Probe failure is non-fatal: the periodic recount backstop heals any miss.
        """
        is_episode = False
        is_auto_capture = False
        try:
            rec = await asyncio.to_thread(self._memory.get, memory_id)
            meta = (rec or {}).get("metadata") or {}
            # isinstance-str mirrors the recount LIKE '%"goal": "%' exactly (any string
            # goal incl. empty matches; null/absent does not) -- probe and recount must
            # agree or the counter drifts
            is_episode = meta.get("type") == "episode" and isinstance(meta.get("goal"), str)
            # Mirrors the auto_capture recount LIKE '%"type": "auto_capture"%' exactly
            is_auto_capture = meta.get("type") == "auto_capture"
        except Exception:
            pass
        try:
            await asyncio.to_thread(self._memory.delete, memory_id=memory_id)
        except Exception as e:
            if "not found" in str(e).lower():
                return
            raise
        # Fire only after a successful delete: firing pre-delete would undercount on
        # delete failure / not-found races
        if is_episode:
            self._fire_episode_delta(-1)
        if is_auto_capture:
            self._fire_auto_capture_delta(-1)

    async def count_episode_memories(self, user_id: str) -> int:
        """Episode count for the consolidation rules-gate counter.

        Predicate mirrors the gate exactly: type == 'episode' and truthy goal, scoped to
        user_id. When the backend exposes count_rows (lancedb_s3), Lance predicate pushdown
        reads only the payload_json column via range GETs (no vector column, no row
        materialization) -- ~10x cheaper than a full pool scan. The payload_json LIKE
        patterns rely on json.dumps default separators (pinned by tests); verified against
        the predicate count on production data (2026-12-01, 471==471). Backends without
        count_rows (in-memory test store, other providers) fall back to a full get_all count.
        """
        count_rows = getattr(getattr(self._memory, "vector_store", None), "count_rows", None)
        if callable(count_rows):
            uid, _ = self._resolve_user_id(user_id)
            filt = _payload_like_pred(['"type": "episode"', '"goal": "', f'"user_id": "{uid}"'])
            try:
                return await asyncio.to_thread(count_rows, filt)
            except Exception:
                logger.warning("count_rows pushdown failed; falling back to full count", exc_info=True)
        all_mem = await self.get_all_memories(user_id)
        # Same predicate as the LIKE pushdown: isinstance-str goal (LIKE '%"goal": "%'
        # matches any string goal incl. empty, excludes null/absent)
        return sum(
            1
            for m in all_mem.results
            if (m.metadata or {}).get("type") == "episode" and isinstance((m.metadata or {}).get("goal"), str)
        )

    async def count_auto_capture_memories(self, user_id: str) -> int:
        """Auto_capture count for the consolidation directives-gate counter (F1).

        Predicate mirrors the directives pass filter exactly: metadata type == 'auto_capture',
        scoped to user_id. count_rows predicate pushdown reads only the payload_json column
        (no vector column, no row materialization); backends without count_rows fall back to
        a full get_all count. Mirrors count_episode_memories.
        """
        count_rows = getattr(getattr(self._memory, "vector_store", None), "count_rows", None)
        if callable(count_rows):
            uid, _ = self._resolve_user_id(user_id)
            filt = _payload_like_pred(['"type": "auto_capture"', f'"user_id": "{uid}"'])
            try:
                return await asyncio.to_thread(count_rows, filt)
            except Exception:
                logger.warning("count_rows pushdown failed; falling back to full count", exc_info=True)
        all_mem = await self.get_all_memories(user_id)
        return sum(1 for m in all_mem.results if (m.metadata or {}).get("type") == "auto_capture")

    async def list_memories_page(self, user_id: str, page: int, page_size: int) -> dict:
        """Paginated memory list (2026-12-04): true server-side pagination when the backend
        exposes list_page (lancedb_s3) -- count via count_rows predicate pushdown and one
        page of rows via limit/offset, replacing the old full-pool pull + Python slice
        (~20MB payload materialization per request, even for page_size=1; the opencode
        plugin count probe fired this per session start).

        Ordering is store-native (Lance row order) and NOT created_at-sorted -- unlike
        get_all_memories, whose ascending sort would require full materialization. Backends
        without list_page (in-memory test store, mobilecloud, s3_vectors, aliyun) fall back
        to the full pull + slice, preserving the old behavior and ordering.

        Intended divergences from get_all_memories (documented, latent-only): `count` is the
        uncapped predicate count (get_all caps at list_top_k), and expired-payload filtering
        is not replicated -- AgentStore never writes expiration_date, so both are inert.
        """
        list_page = getattr(getattr(self._memory, "vector_store", None), "list_page", None)
        count_rows = getattr(getattr(self._memory, "vector_store", None), "count_rows", None)
        if callable(list_page) and callable(count_rows):
            uid, _ = self._resolve_user_id(user_id)
            filt = _payload_like_pred([f'"user_id": "{uid}"'])
            try:
                total = await asyncio.to_thread(count_rows, filt)
                rows = await asyncio.to_thread(list_page, filt, page_size, (page - 1) * page_size)
                # mem0 get_all parity (mem0 memory/main.py _get_all_from_vector_store):
                # memory <- payload["data"]; metadata <- payload minus core/promoted keys
                core_keys = {
                    "data",
                    "hash",
                    "created_at",
                    "updated_at",
                    "id",
                    "text_lemmatized",
                    "attributed_to",
                    "user_id",
                    "agent_id",
                    "run_id",
                    "actor_id",
                    "role",
                    "expiration_date",
                }
                items = []
                for r in rows:
                    payload = r.payload or {}
                    metadata = {k: v for k, v in payload.items() if k not in core_keys}
                    items.append(
                        MemoryItem(
                            id=r.id or "",
                            memory=payload.get("data", ""),
                            user_id=uid,
                            metadata=metadata,
                            refs=metadata.get("refs", []),
                            created_at=payload.get("created_at"),
                        )
                    )
                return {"count": total, "page": page, "page_size": page_size, "results": items}
            except Exception:
                logger.warning("list_page pushdown failed; falling back to full pull", exc_info=True)
        all_mem = await self.get_all_memories(user_id)
        items = all_mem.results[(page - 1) * page_size : page * page_size]
        return {"count": all_mem.total, "page": page, "page_size": page_size, "results": items}

    async def upsert_managed_card(self, user_id: str, card_id: str, text: str, metadata: dict) -> str:
        """Managed singleton card idempotent write (F7/#20b): deterministic ID + backend upsert.

        Payload shape matches rows produced by mem0 add(infer=False) (data/text_lemmatized/
        hash(md5)/created_at/updated_at/user_id + caller metadata), ensuring read paths
        (get/list/search/sweep) are indistinguishable. Bypassing mem0.add gives explicit
        ID control (mem0's internal uuid4 is unpredictable and non-formula-reconstructable);
        mem0 history.db does not record this path--managed card history is covered by
        the consolidation audit trail, acceptable.

        Backend capability: prefer native upsert (LanceDBS3's merge_insert, atomic
        single-row); otherwise fallback delete+insert on same ID (best-effort; two devices
        at the same instant have a tiny dual-row window for the fallback path; next
        upsert/delete self-heals).
        """
        text = self._redact_text(text)
        metadata = self._redact_messages(metadata or {})

        def _upsert():
            from mem0.utils.lemmatization import lemmatize_for_bm25

            now = datetime.now(UTC).isoformat()
            payload = dict(metadata or {})
            payload.update(
                {
                    "data": text,
                    "text_lemmatized": lemmatize_for_bm25(text),
                    "hash": hashlib.md5(text.encode()).hexdigest(),
                    "created_at": payload.get("created_at") or now,
                    "updated_at": now,
                    "user_id": user_id,
                }
            )
            vector = self._memory.embedding_model.embed(text, "add")
            vs = self._memory.vector_store
            if hasattr(vs, "upsert"):
                vs.upsert(vectors=[vector], payloads=[payload], ids=[card_id])
            else:
                try:
                    vs.delete(card_id)
                except Exception:
                    pass
                vs.insert(vectors=[vector], payloads=[payload], ids=[card_id])

        await asyncio.to_thread(_upsert)
        return card_id

    async def delete_all_memories(
        self,
        user_id: str,
        app_id: str | None = None,
        run_id: str | None = None,
        agent_id: str | None = None,
    ) -> int:
        """Delete memories for a user, optionally narrowed by project/run/agent.

        With no scope filters this remains the mem0-compatible user-wide wipe. When a
        filter is present, list the user's pool and delete only rows whose payload
        matches every supplied dimension (mem0's delete_all has no app_id dimension).
        """
        uid, _ = self._resolve_user_id(user_id)
        filters = {
            key: value
            for key, value in (("app_id", app_id), ("run_id", run_id), ("agent_id", agent_id))
            if value is not None
        }
        if not filters:
            existing = await self.get_all_memories(user_id=uid)
            count = existing.total
            await asyncio.to_thread(self._memory.delete_all, user_id=uid)
            return count

        records = await self._list_pool_records(uid)

        def _matches(record: dict) -> bool:
            metadata = record.get("metadata") or {}
            for key, value in filters.items():
                # Session-scoped auto-capture rows carry only metadata.session_id;
                # explicit session-scope writes carry run_id. Match either so older
                # session data is not silently left behind.
                if key == "run_id":
                    actual = metadata.get("run_id", record.get("run_id"))
                    if value in (actual, metadata.get("session_id")):
                        continue
                    return False
                actual = metadata.get(key, record.get(key))
                if actual != value:
                    return False
            return True

        victim_ids = [record["id"] for record in records if _matches(record)]

        def _delete_matching() -> int:
            deleted = 0
            for memory_id in victim_ids:
                try:
                    self._memory._delete_memory(memory_id)
                    deleted += 1
                except ValueError:
                    # Already removed by a concurrent delete: ensure-gone is idempotent.
                    pass
            return deleted

        return await asyncio.to_thread(_delete_matching)

    async def list_entities(self) -> dict:
        """Enumerate user/agent/app/run entities and their memory counts.

        Probes the vector store directly (no user-id filter) collecting up to 10000 rows,
        then returns ``{group: {entity_id: count}}``. Falls back to mem0 get_all when the
        provider exposes no list surface.
        """
        entities: dict[str, dict[str, int]] = {"users": {}, "agents": {}, "apps": {}, "runs": {}}
        field_to_key = {"user_id": "users", "agent_id": "agents", "app_id": "apps", "run_id": "runs"}

        def add_meta(meta: dict) -> None:
            for field, key in field_to_key.items():
                val = meta.get(field)
                if val:
                    entities[key][val] = entities[key].get(val, 0) + 1

        vs = getattr(self._memory, "vector_store", None)
        list_fn = getattr(vs, "list", None) if vs else None
        if callable(list_fn):
            import inspect

            params = inspect.signature(list_fn).parameters
            kwargs = {}
            if "filters" in params:
                kwargs["filters"] = None
            if "top_k" in params:
                kwargs["top_k"] = 10000
            elif "limit" in params:
                kwargs["limit"] = 10000
            batches = await asyncio.to_thread(list_fn, **kwargs)
            for batch in batches or []:
                for o in batch or []:
                    add_meta(dict(o.payload or {}))
        else:
            results = await asyncio.to_thread(self._memory.get_all, top_k=10000)
            for r in (results or {}).get("results", []) or []:
                add_meta(r.get("metadata", {}) or {})

        return {k: dict(sorted(v.items())) for k, v in entities.items()}

    # ------------------------------------------------------------------
    # Session cascade delete (T2)
    # ------------------------------------------------------------------

    async def _list_pool_records(self, uid: str) -> list[dict]:
        """Uncapped pool listing for the delete_session cascade.

        mem0 get_all is capped at list_top_k (default 10000) and namespaces that
        overflow the cap silently under-delete (observed 2026-11-26: a 455-memory
        session reported deleted_memories:0 with ~11,200 records in the pool). This
        helper goes straight to the vector store's uncapped list surface and
        normalizes each row to the mem0 get_all record shape the cascade consumes
        ({"id", "metadata": {...}}). Rows are restricted to the canonical uid
        (payload.user_id) so shared tables never over-collect. Falls back to capped
        get_all when the provider exposes no list surface."""
        vs = getattr(self._memory, "vector_store", None)
        list_fn = getattr(vs, "list", None) if vs else None
        if callable(list_fn):
            # Provider signatures differ: lancedb_s3 uses top_k (None = uncapped),
            # mem0 built-ins use limit (int required). Dispatch by introspection.
            import inspect

            params = inspect.signature(list_fn).parameters
            kwargs = {}
            if "filters" in params:
                kwargs["filters"] = None
            if "top_k" in params:
                kwargs["top_k"] = 1_000_000  # explicit cap: qdrant scroll requires int
            elif "limit" in params:
                kwargs["limit"] = 1_000_000
            batches = await asyncio.to_thread(list_fn, **kwargs)
            records = []
            for batch in batches or []:
                for o in batch or []:
                    meta = dict(o.payload or {})
                    if meta.get("user_id", uid) != uid:
                        continue
                    records.append(
                        {
                            "id": o.id,
                            "memory": meta.get("data", ""),
                            "hash": meta.get("hash"),
                            "created_at": meta.get("created_at"),
                            "updated_at": meta.get("updated_at"),
                            "metadata": meta,
                        }
                    )
            return records
        results = await asyncio.to_thread(self._memory.get_all, filters={"user_id": uid}, top_k=1_000_000)
        return results.get("results", [])

    async def delete_session(self, user_id: str, session_id: str) -> dict:
        """Delete a session and cascade-delete associated content

        Cascade scope:
        1. Memories: metadata.session_id==sid (including episode/task derived memories);
           refs matching /{sid}/ paths; refs/member_ids pointing to delete-target-set
           derived memories (e.g. rules citing episodes)
        2. Objects: all objects under recall/{uid}/{sid}/ and sessions/{uid}/{sid}/ prefixes
        3. Cursors: sync/cursor.json, consolidation/state.json entries for this sid

        Serialized with in-flight adds via the same per-(uid, session) lock as
        add_messages (o3 review F1): otherwise a delete running while an add was
        parked inside mem0 wiped the session objects, and the add's later checkpoint
        advance resurrected .add_checkpoint.json under the wiped prefix -- reusing the
        deterministic daily session name would then silently skip distillation
        (total <= last_count) until merged count exceeded the stale checkpoint.

        Returns {session_id, deleted_memories, deleted_objects, cursors_purged}
        """
        uid, _ = self._resolve_user_id(user_id)
        async with self._get_add_lock(uid, session_id):
            return await self._delete_session_inner(uid, session_id)

    async def _delete_session_inner(self, uid: str, session_id: str) -> dict:
        """delete_session body; caller holds the per-(uid, session) add lock."""

        # 1. Collect cascade memories (uncapped pool scan -- mem0 get_all caps at
        #    list_top_k and silently truncates crowded namespaces)
        records = await self._list_pool_records(uid)
        direct, by_ref = [], []
        for r in records:
            meta = r.get("metadata") or {}
            refs = [str(x) for x in (meta.get("refs") or [])]
            if meta.get("session_id") == session_id:
                direct.append(r)
            elif any(f"/{session_id}/" in ref or ref.endswith(f"/{session_id}") for ref in refs):
                by_ref.append(r)
        deleted_ids = {r.get("id") for r in direct + by_ref}
        transitive = []
        for r in records:
            if r.get("id") in deleted_ids:
                continue
            meta = r.get("metadata") or {}
            linked = {str(x) for x in (meta.get("refs") or [])} | {str(x) for x in (meta.get("member_ids") or [])}
            if deleted_ids & linked:
                transitive.append(r)
        for r in direct + by_ref + transitive:
            # Idempotent delete: a concurrent exact-hash sweep (parallel importers) may have
            # already removed one of the cascade targets — must not 500 the whole delete
            await self.delete_memory(r.get("id"))
        deleted_memories = len(direct) + len(by_ref) + len(transitive)

        # 2. Delete objects (list_files backend semantic differences: S3 returns
        # relative-to-prefix paths, Local returns full paths)
        deleted_objects = 0
        for prefix in (f"recall/{uid}/{session_id}", f"sessions/{uid}/{session_id}"):
            for f in await self._storage.list_files(prefix, recursive=True):
                key = f if f.startswith(prefix) else f"{prefix}/{f}"
                await self._storage.remove(key)
                deleted_objects += 1

        # 3. Purge cursors (best-effort: skip missing/corrupt files; multi-target
        #    sync/cursor.json + sync/cursor-{idx}.json all scanned)
        cursors_purged = []
        cursor_paths = ["sync/cursor.json"]
        try:
            for f in await self._storage.list_files("sync", recursive=False):
                name = f.rsplit("/", 1)[-1]
                if name.startswith("cursor-") and name.endswith(".json"):
                    cursor_paths.append(f if "/" in f else f"sync/{name}")
        except Exception:
            pass
        for cursor_path in cursor_paths:
            try:
                async with self._storage.open(cursor_path) as f:
                    cursor = json.loads(f.read().decode("utf-8"))
                if session_id in cursor:
                    del cursor[session_id]
                    await self._storage.store(cursor_path, json.dumps(cursor, ensure_ascii=False), overwrite=True)
                    cursors_purged.append(cursor_path)
            except (FileNotFoundError, json.JSONDecodeError):
                continue
        # 3b. Purge delta-fingerprint sidecars (cursor format v2): the sidecar
        #     index matches its cursor file (cursor.json -> 0, cursor-N.json -> N).
        for cursor_path in cursor_paths:
            name = cursor_path.rsplit("/", 1)[-1]
            if name == "cursor.json":
                idx = 0
            else:
                digits = name[len("cursor-") : -len(".json")]
                if not digits.isdigit():
                    continue  # stray cursor-*.json not written by SyncService
                idx = int(digits)
            try:
                await self._storage.remove(f"sync/hashes/{idx}/{session_id}.json")
            except Exception:
                pass  # best-effort: absent sidecar must not fail the delete
        try:
            async with self._storage.open("consolidation/state.json") as f:
                state = json.loads(f.read().decode("utf-8"))
            changed = False
            for section in ("sessions", "tasks"):
                if session_id in state.get(section, {}):
                    del state[section][session_id]
                    changed = True
            if changed:
                await self._storage.store(
                    "consolidation/state.json",
                    json.dumps(state, ensure_ascii=False, indent=2),
                    overwrite=True,
                )
                cursors_purged.append("consolidation/state.json")
        except (FileNotFoundError, json.JSONDecodeError):
            pass

        logger.info(
            f"Session cascade delete: {session_id} (memories {deleted_memories}, "
            f"objects {deleted_objects}, cursors {len(cursors_purged)})"
        )
        return {
            "session_id": session_id,
            "deleted_memories": deleted_memories,
            "deleted_objects": deleted_objects,
            "cursors_purged": cursors_purged,
        }

    # ------------------------------------------------------------------
    # Knowledge document import (RAG memory, p5)
    # ------------------------------------------------------------------

    async def import_knowledge_doc(
        self,
        source: str,
        data: "str | bytes",
        user_id: str,
        infer: bool = False,
        tags: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict:
        """Import a knowledge document: source stored under knowledge/ prefix + chunks ingested (unified collection)

        Flow:
        1. Extract text (pdf via pypdf) and chunk (md heading-aware / plain text paragraphs)
        2. Idempotent check against manifest (knowledge/{uid}/_index/{doc_id}.json, skip by chunk_hash)
        3. dry_run returns plan only, writes no data
        4. Source document content-addressed at knowledge/{uid}/{md5(content)}-{basename}
           (same-name conflict resolution: files in different dirs with same name do not overwrite;
           any content change = new doc_id = new document full import, old version objects/vectors
           left as orphans--v1 no physical cleanup)
        5. Chunk-by-chunk mem0 add (metadata: type=knowledge/source/chunk_index/tags/refs)

        Returns: {source, doc_id, s3_path, chunks_total, chunks_new, chunks_skipped,
                  memories_created, dry_run}
        """
        from .knowledge import chunk_document, chunk_hash, extract_text

        await self._check_migration_gate()  # Block writes when migration lock/tombstone present (p7)

        uid, origin = self._resolve_user_id(user_id)
        raw = data.encode("utf-8") if isinstance(data, str) else data

        doc_id = hashlib.md5(raw).hexdigest()  # Content-addressed primary key (fixed 32 hex)

        # 1. Extract text + chunk
        text = extract_text(source, raw)
        if not text.strip():
            raise ValueError(
                f"Document has no usable text: {source} (scanned PDF without text layer, not yet supported)"
            )
        chunks = chunk_document(source, text)
        if not chunks:
            raise ValueError(f"Document chunks are empty: {source}")

        # 2. Read manifest, idempotent check (content-addressed: same content = same doc_id = same manifest)
        manifest_key = self._knowledge_manifest_key(uid, doc_id)
        manifest = await self._read_knowledge_manifest(manifest_key)
        chunk_records = [{"index": i, "hash": chunk_hash(c), "text": c} for i, c in enumerate(chunks)]
        needs_infer_upgrade = infer and not manifest.get("infer_applied", False)
        if needs_infer_upgrade:
            new_chunks = chunk_records  # re-process ALL chunks through LLM (verbatim→infer upgrade)
            skipped = 0
        else:
            known_hashes = {c["hash"] for c in manifest.get("chunks", [])}
            new_chunks = [c for c in chunk_records if c["hash"] not in known_hashes]
            skipped = len(chunk_records) - len(new_chunks)

        result = {
            "source": source,
            "doc_id": doc_id,
            "chunks_total": len(chunk_records),
            "chunks_new": len(new_chunks),
            "chunks_skipped": skipped,
            "memories_created": 0,
            "dry_run": dry_run,
        }
        # 3. dry_run: report plan only
        if dry_run:
            result["s3_path"] = manifest.get("s3_path")
            if needs_infer_upgrade:
                result["infer_upgrade"] = True
                result["chunks_new"] = result["chunks_total"]
                result["chunks_skipped"] = 0
            return result

        # 4. Source document content-addressed: md5(content)-basename (cross-dir same-name no overwrite; content change
        # = new object)
        base = source.rsplit("/", 1)[-1]
        storage_key = f"knowledge/{uid}/{doc_id}-{base}"
        if isinstance(data, bytes):
            import io

            s3_path = await self._storage.store(storage_key, io.BytesIO(data), overwrite=True)
        else:
            s3_path = await self._storage.store(storage_key, data, overwrite=True)
        result["s3_path"] = s3_path

        # 5. Ingest chunk by chunk (unified collection, type=knowledge tag)
        doc_tags = sorted(set((manifest.get("tags") or []) + (tags or [])))
        memory_ids = {c["hash"]: c["memory_id"] for c in manifest.get("chunks", [])}
        created_all: list[dict] = []  # For batch auto-tagging after infer completes
        # Delete old verbatim chunk memories before re-adding with infer (upgrade path)
        if needs_infer_upgrade:
            for rec in manifest.get("chunks", []):
                old_id = rec.get("memory_id")
                if old_id:
                    try:
                        await asyncio.to_thread(self._memory.delete, memory_id=old_id)
                    except Exception:
                        pass
            memory_ids = {}  # reset for fresh memory ID tracking
        for rec in new_chunks:
            metadata = {
                "type": "knowledge",
                "source": source,
                "chunk_index": rec["index"],
                "chunk_hash": rec["hash"],
                "refs": [s3_path],
            }
            if doc_tags:
                metadata["tags"] = doc_tags
            if origin:
                metadata["origin_user_id"] = origin
            add_kwargs: dict = {
                "messages": [{"role": "user", "content": rec["text"]}],
                "user_id": uid,
                "infer": infer,
                "metadata": metadata,
            }
            if infer:
                # Echo pollution guardrail (infer path measured 26% noise from existing memories being restated)
                add_kwargs["prompt"] = _DEDUP_GUARD_PROMPT
            try:
                add_result = await self._mem0_add(add_kwargs)
            except BudgetExceeded as e:
                # Daily budget: stop ingesting further chunks; manifest below records only the
                # chunks already written, so a re-import cleanly resumes the remainder.
                logger.warning(f"knowledge import stopped early (budget): {e}")
                result["budget_exceeded"] = True
                break
            created = add_result.get("results", [])
            result["memories_created"] += len(created)
            if created:
                memory_ids[rec["hash"]] = created[0].get("id", "")
                created_all.extend(c for c in created if c.get("id") and c.get("memory"))

        # Auto-tagging (infer path only; 1 LLM call per entire document; union with --tags, manual takes priority)
        if infer and created_all:
            auto_tags = await self._suggest_tags([c["memory"] for c in created_all])
            for c, auto in zip(created_all, auto_tags):
                merged = sorted(set(doc_tags) | set(auto))
                if merged:
                    try:
                        await self.update_memory(c["id"], metadata={"tags": merged})
                    except Exception:
                        continue

        # 6. Update manifest (old hash records kept: deleted chunks when doc shrinks left as traces, v1 no physical
        # vector deletion)
        await self._storage.store(
            manifest_key,
            json.dumps(
                {
                    "source": source,
                    "doc_id": doc_id,
                    "storage_key": storage_key,
                    "s3_path": s3_path,
                    "tags": doc_tags,
                    "encoding": "binary" if isinstance(data, bytes) else "text",
                    "infer_applied": infer
                    if not (needs_infer_upgrade and result.get("budget_exceeded"))
                    else manifest.get("infer_applied", False),
                    "chunks": [
                        {"index": r["index"], "hash": r["hash"], "memory_id": memory_ids.get(r["hash"], "")}
                        for r in chunk_records
                    ],
                    "updated_at": time.time(),
                },
                ensure_ascii=False,
                indent=2,
            ),
            overwrite=True,
        )
        logger.info(
            f"Knowledge import: {source} ({len(new_chunks)} new chunks / {skipped} skipped"
            f" -> {result['memories_created']} memories, infer={infer})"
        )
        return result

    @staticmethod
    def _knowledge_manifest_key(uid: str, doc_id: str) -> str:
        """Manifest key (content-addressed: doc_id=md5(document bytes))"""
        return f"knowledge/{uid}/_index/{doc_id}.json"

    async def _read_knowledge_manifest(self, manifest_key: str) -> dict:
        try:
            async with self._storage.open(manifest_key) as f:
                return json.loads(f.read().decode("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    async def get_knowledge_doc_content(self, user_id: str, source: str) -> dict | None:
        """Look up knowledge document original text by source (refs traceability loop closure)

        md/txt return original text; pdf returns pypdf-extracted text (Agent-readable).
        Truncated at 200K characters (truncated flag). Returns None if document does not exist.

        Post content-addressing, source->object lookup uses manifest scan: for same-name
        multi-version, pick latest updated_at; if no manifest hit, fall back to legacy
        knowledge/{uid}/{source} key (pre-T7 imports still queryable).
        """
        from .knowledge import extract_text

        uid, _ = self._resolve_user_id(user_id)
        manifest = await self._find_knowledge_manifest_by_source(uid, source)
        if manifest:
            storage_key = manifest.get("storage_key") or f"knowledge/{uid}/{source}"
        else:
            storage_key = f"knowledge/{uid}/{source}"  # Legacy format fallback
        try:
            async with self._storage.open(storage_key) as f:
                data = f.read()
        except FileNotFoundError:
            return None

        manifest = manifest or {}
        is_pdf = source.lower().endswith(".pdf")
        content = extract_text(source, data) if is_pdf else data.decode("utf-8")
        truncated = len(content) > 200_000
        if truncated:
            content = content[:200_000]
        return {
            "source": source,
            "doc_id": manifest.get("doc_id"),
            "s3_path": manifest.get("s3_path"),
            "encoding": "binary(pdf→text)" if is_pdf else "text",
            "tags": manifest.get("tags", []),
            "truncated": truncated,
            "content": content,
        }

    async def _find_knowledge_manifest_by_source(self, uid: str, source: str) -> dict | None:
        """Find latest manifest by logical name (same-name multi-version picks latest updated_at)"""
        best = None
        for m in await self._list_knowledge_manifests(uid):
            if m.get("source") != source:
                continue
            if best is None or (m.get("updated_at") or 0) > (best.get("updated_at") or 0):
                best = m
        return best

    async def _list_knowledge_manifests(self, uid: str) -> list[dict]:
        """Read all manifests under knowledge/{uid}/_index/ (skip corrupt JSON)"""
        prefix = f"knowledge/{uid}/_index"
        files = await self._storage.list_files(prefix, recursive=False)
        manifests = []
        for f in files:
            if not f.endswith(".json"):
                continue
            key = f if f.startswith(prefix) else f"{prefix}/{f}"
            try:
                async with self._storage.open(key) as fp:
                    manifests.append(json.loads(fp.read().decode("utf-8")))
            except (FileNotFoundError, json.JSONDecodeError):
                continue
        return manifests

    async def list_knowledge_docs(self, user_id: str) -> list[dict]:
        """List imported knowledge documents (read all manifests under knowledge/{uid}/_index/)

        list_files backend semantic inconsistency: Local returns paths relative to
        storage root, S3 returns paths relative to directory_path; join accordingly
        based on prefix match, compatible with both backends.
        """
        uid, _ = self._resolve_user_id(user_id)
        docs = [
            {
                "source": m.get("source"),
                "doc_id": m.get("doc_id"),
                "s3_path": m.get("s3_path"),
                "tags": m.get("tags", []),
                "chunks": len(m.get("chunks", [])),
                "updated_at": m.get("updated_at"),
            }
            for m in await self._list_knowledge_manifests(uid)
        ]
        return sorted(docs, key=lambda d: d.get("source") or "")

    async def get_session_episodes(self, user_id: str, session_id: str) -> list[dict]:
        """Get all episodes precipitated from a session (sorted by episode_index, for replay timeline)

        v1 uses get_all then metadata filter (small memory volume; pushdown to vector store
        when scaling). top_k defaults to 10000, see config memory.list_top_k.
        """
        uid, _ = self._resolve_user_id(user_id)
        results = await asyncio.to_thread(self._memory.get_all, filters={"user_id": uid}, top_k=self._config.list_top_k)
        results_list = results.get("results", [])
        episodes = []
        for r in results_list:
            meta = r.get("metadata", {}) or {}
            if meta.get("type") == "episode" and meta.get("session_id") == session_id:
                episodes.append(
                    {
                        "id": r.get("id", ""),
                        "memory": r.get("memory", ""),
                        "goal": meta.get("goal"),
                        "outcome": meta.get("outcome"),
                        "lesson": meta.get("lesson"),
                        "scene": meta.get("scene"),
                        "occurred_at": meta.get("occurred_at"),
                        "episode_index": meta.get("episode_index", 0),
                        "refs": meta.get("refs", []),
                    }
                )
        if len(results_list) >= self._config.list_top_k:
            ep_total = await self.count_episode_memories(uid)
            logger.warning(
                f"Session {session_id[:8]} episode timeline may be incomplete: "
                f"global episodes {ep_total}, scan capped at {self._config.list_top_k}"
            )
        return sorted(episodes, key=lambda e: e.get("episode_index") or 0)

    # ------------------------------------------------------------------
    # Artifact management
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_artifact_filename(filename: str | None) -> str | None:
        if filename is None:
            return None
        name = filename.strip()
        if not name:
            return None
        name = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
        return name or None

    @staticmethod
    def _normalize_artifact_description(description: str | None) -> str | None:
        if description is None:
            return None
        value = description.strip()
        return value or None

    @staticmethod
    def _normalize_artifact_tags(tags: list[str] | None) -> list[str]:
        if not tags:
            return []
        if isinstance(tags, str):
            tags = tags.split(",")
        return sorted({str(tag).strip() for tag in tags if str(tag).strip()})

    @staticmethod
    def _legacy_artifact_filename(description: str | None) -> str | None:
        """Recover original filename from pre-filename metadata (best effort)."""
        if not description:
            return None
        desc = description.strip()
        prefix = "auto-captured artifact: "
        if desc.startswith(prefix):
            desc = desc[len(prefix) :].strip()
        if "/" in desc or "\\" in desc:
            base = desc.replace("\\", "/").rsplit("/", 1)[-1].strip()
            return base or None
        if desc and " " not in desc and "." in desc:
            return desc
        return None

    @classmethod
    def _with_artifact_defaults(cls, index: dict) -> dict:
        """Fill metadata fields missing from legacy _index files on read."""
        item = dict(index)
        item["filename"] = cls._normalize_artifact_filename(item.get("filename")) or cls._legacy_artifact_filename(
            item.get("description")
        )
        item["tags"] = cls._normalize_artifact_tags(item.get("tags"))
        item["updated_at"] = item.get("updated_at") or item.get("created_at")
        return item

    async def _read_artifact_index(self, artifact_id: str) -> dict | None:
        try:
            async with self._storage.open(f"artifacts/_index/{artifact_id}.json") as f:
                index = json.loads(f.read().decode("utf-8"))
        except FileNotFoundError:
            return None
        return self._with_artifact_defaults(index)

    async def save_artifact(
        self,
        content: "str | bytes | 'typing.BinaryIO'",
        type: str,
        session_id: str,
        user_id: str,
        description: str | None = None,
        filename: str | None = None,
        tags: list[str] | None = None,
    ) -> Artifact:
        """Save artifact to object storage (supports text str, binary bytes, streaming BinaryIO)

        Flow:
        1. Artifact content written to object storage (artifacts/{user_id}/{session_id}/)
        2. Write _index pointer file (with encoding: text/binary)
        3. Return Artifact model (with S3 path; binary not embedded in content)

        BinaryIO (multipart upload FileUpload) streams directly to storage.store -> S3,
        no base64, no memory explosion.
        """
        uid, origin = self._resolve_user_id(user_id)

        # Size check (guard; default cap 5GB, configurable)
        max_bytes = int(self._config.artifacts.get("max_size_mb", 5120)) * 1024 * 1024
        if isinstance(content, bytes):
            size_bytes = len(content)
        elif isinstance(content, str):
            size_bytes = len(content.encode("utf-8"))
        else:
            # BinaryIO: seek for size (SpooledTemporaryFile supported), no pre-read into memory
            content.seek(0, 2)
            size_bytes = content.tell()
            content.seek(0)
        if size_bytes > max_bytes:
            raise ValueError(
                f"Artifact size {size_bytes / 1024 / 1024:.1f}MB exceeds limit {max_bytes / 1024 / 1024:.0f}MB"
            )

        artifact_id = f"art-{uuid.uuid4().hex[:8]}"
        artifact_path = f"artifacts/{uid}/{session_id}/{artifact_id}.{type}"

        if isinstance(content, bytes):
            import io

            encoding = "binary"
            s3_path = await self._storage.store(artifact_path, io.BytesIO(content), overwrite=True)
            embedded = None  # Binary not embedded in model
        elif isinstance(content, str):
            encoding = "text"
            s3_path = await self._storage.store(artifact_path, content, overwrite=True)
            embedded = content if len(content) < 10240 else None  # <10KB stored directly
        else:
            # BinaryIO streaming upload (boto3 upload_fileobj chunked read, no memory explosion)
            try:
                content.seek(0)
            except Exception:
                pass
            encoding = "binary"
            s3_path = await self._storage.store(artifact_path, content, overwrite=True)
            embedded = None

        filename = self._normalize_artifact_filename(filename)
        description = self._normalize_artifact_description(description)
        tags = self._normalize_artifact_tags(tags)
        artifact = Artifact(
            artifact_id=artifact_id,
            session_id=session_id,
            user_id=uid,
            type=type,
            content=embedded,
            s3_path=s3_path,
            size_bytes=size_bytes,
            filename=filename,
            description=description,
            tags=tags,
        )
        artifact.updated_at = artifact.created_at

        # Write _index pointer file: artifact_id -> s3 path, GET /artifacts/{id} O(1) resolution
        index_data = {
            "artifact_id": artifact_id,
            "s3_path": s3_path,
            "storage_key": artifact_path,
            "type": type,
            "session_id": session_id,
            "user_id": uid,
            "filename": filename,
            "description": description,
            "tags": tags,
            "size_bytes": artifact.size_bytes,
            "created_at": artifact.created_at,
            "updated_at": artifact.updated_at,
            "encoding": encoding,
        }
        if origin:
            index_data["origin_user_id"] = origin
        await self._storage.store(
            f"artifacts/_index/{artifact_id}.json",
            json.dumps(index_data, ensure_ascii=False),
            overwrite=True,
        )

        logger.info(f"Artifact saved: {artifact_id} -> {s3_path} ({encoding}, {size_bytes}B)")
        return artifact

    async def get_artifact(self, artifact_id: str) -> dict | None:
        """Read artifact by artifact_id (_index pointer resolution)

        Small text artifacts include content; small binary artifacts include
        content_base64 (for download/restore); large artifacts return metadata only.
        Returns None if not found.
        """
        index = await self._read_artifact_index(artifact_id)
        if index is None:
            return None

        encoding = index.get("encoding", "text")
        size = index.get("size_bytes") or 0
        if encoding == "binary" and size < 1_048_576:
            # Small binary artifact: return content as base64, for CLI download/restore
            import base64

            try:
                async with self._storage.open(index["storage_key"]) as f:
                    index["content_base64"] = base64.b64encode(f.read()).decode("ascii")
            except FileNotFoundError:
                pass
        elif encoding == "text":
            text_types = {"code", "document", "text", "md", "markdown", "html", "json", "txt"}
            if index.get("type") in text_types and size < 65536:
                try:
                    async with self._storage.open(index["storage_key"]) as f:
                        index["content"] = f.read().decode("utf-8")
                except (FileNotFoundError, UnicodeDecodeError):
                    pass
        return index

    async def _list_artifact_files(self, user_id: str, session_id: str | None = None) -> tuple[str, list[str]]:
        uid, _ = self._resolve_user_id(user_id)
        prefix = f"artifacts/{uid}/{session_id}" if session_id else f"artifacts/{uid}"
        files = await self._storage.list_files(prefix, recursive=True)
        # LocalFileStorage.rglob order is filesystem-dependent; sort for stable pagination.
        files = sorted(f for f in files if (f.rsplit("/", 1)[-1] or "") not in ("", "_index"))
        return uid, files

    async def _artifact_list_item(self, storage_key: str, uid: str, session_id: str | None) -> dict:
        """Build metadata-only list item for one artifact file (never reads content)."""
        parts = storage_key.split("/")
        name = parts[-1]
        artifact_id = name.rsplit(".", 1)[0] if "." in name else name
        art_type = name.rsplit(".", 1)[-1] if "." in name else "unknown"
        fallback_session = session_id or (parts[-2] if len(parts) >= 2 else None)
        index = await self._read_artifact_index(artifact_id)
        if index is None:
            return {
                "artifact_id": artifact_id,
                "type": art_type,
                "session_id": fallback_session,
                "user_id": uid,
                "filename": None,
                "description": None,
                "tags": [],
                "size_bytes": None,
                "created_at": None,
                "updated_at": None,
                "s3_key": storage_key,
            }
        item = {
            "artifact_id": index.get("artifact_id", artifact_id),
            "type": index.get("type", art_type),
            "session_id": index.get("session_id", fallback_session),
            "user_id": index.get("user_id", uid),
            "filename": index.get("filename"),
            "description": index.get("description"),
            "tags": index.get("tags", []),
            "size_bytes": index.get("size_bytes"),
            "created_at": index.get("created_at"),
            "updated_at": index.get("updated_at"),
            "s3_key": storage_key,
        }
        if index.get("s3_path"):
            item["s3_path"] = index["s3_path"]
        if index.get("origin_user_id"):
            item["origin_user_id"] = index["origin_user_id"]
        return item

    async def list_artifacts(self, user_id: str, session_id: str | None = None) -> list[dict]:
        """List artifact metadata (prefix scan; no content reads)."""
        uid, files = await self._list_artifact_files(user_id, session_id)
        return [await self._artifact_list_item(f, uid, session_id) for f in files]

    async def list_artifacts_page(
        self,
        user_id: str,
        session_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        """Paginated metadata-only artifact list (stable path ordering)."""
        if page < 1:
            raise ValueError("page must be >= 1")
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        uid, files = await self._list_artifact_files(user_id, session_id)
        total = len(files)
        start = (page - 1) * page_size
        items = [await self._artifact_list_item(f, uid, session_id) for f in files[start : start + page_size]]
        return {"artifacts": items, "total": total, "page": page, "page_size": page_size}

    async def update_artifact(self, artifact_id: str, updates: dict) -> dict | None:
        """Partially update artifact metadata (_index only; content stays immutable)."""
        index = await self._read_artifact_index(artifact_id)
        if index is None:
            return None
        changed = False
        if "filename" in updates:
            index["filename"] = self._normalize_artifact_filename(updates["filename"])
            changed = True
        if "description" in updates:
            index["description"] = self._normalize_artifact_description(updates["description"])
            changed = True
        if "tags" in updates:
            index["tags"] = self._normalize_artifact_tags(updates["tags"])
            changed = True
        if not changed:
            return index
        index["updated_at"] = time.time()
        await self._storage.store(
            f"artifacts/_index/{artifact_id}.json",
            json.dumps(index, ensure_ascii=False),
            overwrite=True,
        )
        logger.info(f"Artifact updated: {artifact_id}")
        return index

    async def delete_artifact(self, artifact_id: str) -> None:
        """Delete artifact and its _index pointer (not cascaded by delete_session)

        Raises:
            FileNotFoundError: Artifact not found
        """
        index = await self._read_artifact_index(artifact_id)
        if index is None:
            raise FileNotFoundError(f"Artifact not found: {artifact_id}")
        storage_key = index.get("storage_key", "")
        index_path = f"artifacts/_index/{artifact_id}.json"
        if storage_key:
            await self._storage.remove(storage_key)
        await self._storage.remove(index_path)
        logger.info(f"Artifact deleted: {artifact_id} (storage_key={storage_key})")

    # ------------------------------------------------------------------
    # Session history
    # ------------------------------------------------------------------

    async def get_session_history(self, user_id: str, session_id: str) -> list[dict]:
        """Read complete session history from object storage

        Read order: recall/ (plugin-caught raw messages) -> sessions/ (syncer backup, assembled
        checkpoint + delta view with OpenCode full message parts). Fixes the gap where
        synced-but-not-caught sessions show empty on session show.
        """
        uid, _ = self._resolve_user_id(user_id)
        session_path = f"recall/{uid}/{session_id}/messages.json"
        try:
            async with self._storage.open(session_path) as f:
                data = json.loads(f.read().decode("utf-8"))
                return data.get("messages", [])
        except FileNotFoundError:
            pass
        # Fallback: syncer backup (OpenCode native parts structure -> convert to {role, content} flat messages).
        # Assembled checkpoint + delta tail (#7): raw export.json would miss post-checkpoint deltas.
        from agentstore import session_export

        export = await session_export.assemble(self._storage, uid, session_id)
        if export is None:
            return []
        messages = []
        for m in export.get("messages", []):
            role = (m.get("info") or {}).get("role", "?")
            texts = [p.get("text", "") for p in (m.get("parts") or []) if p.get("type") == "text" and p.get("text")]
            content = "\n".join(t for t in texts if t).strip()
            if content:
                messages.append({"role": role, "content": content})
        return messages

    async def list_sessions(self, user_id: str) -> list[dict]:
        """List all user sessions (with title/message_count/created_at/updated_at)

        list_files returns paths relative to recall/{uid} ({session_id}/messages.json),
        first segment is session_id. Fields come from same-directory meta.json (first
        written by add_messages); the sync-side backup title (official, user-renamable)
        has authority over the recall-derived first-captured-message title, which is
        sticky event noise. Remaining fields use a fallback chain for sync-side sessions:
        sessions/{uid}/{sid}/info.json (#7+ KB-scale overlay) -> full export.json
        (legacy) -> rollout.jsonl (filesystem sync). Sessions without any metadata get
        None fields (CLI displays placeholder). Per-session reads run 16-way concurrent
        so remote object storage RTT does not stack linearly.
        Sorted by updated_at ascending (newest at tail, consistent with mem list's
        created_at ascending), entries without updated_at fallback to tail.
        """
        uid, _ = self._resolve_user_id(user_id)
        session_ids = set()
        # ① recall/ — plugin real-time captured sessions (via messages.json)
        files = await self._storage.list_files(f"recall/{uid}", recursive=True)
        for f in files:
            parts = f.split("/")
            if len(parts) >= 2 and parts[-1] == "messages.json":
                session_ids.add(parts[-2])
        # ② sessions/ — syncer backup sessions (export.json for api targets,
        #    rollout.jsonl for codex filesystem targets);
        #    sessions only here are invisible without this scan (e.g. zl sessions
        #    or sessions synced but never caught by the plugin)
        try:
            session_files = await self._storage.list_files(f"sessions/{uid}", recursive=True)
        except Exception:
            session_files = []
        sessions_only = set()
        rollout_only = set()
        backed_up = set()  # sessions with a sync-side backup object (info.json or export.json)
        for f in session_files:
            parts = f.split("/")
            if len(parts) >= 2 and parts[-1] == "export.json":
                sid = parts[-2]
                backed_up.add(sid)
                if sid not in session_ids:
                    sessions_only.add(sid)
                session_ids.add(sid)
            elif len(parts) >= 2 and parts[-1] == "info.json":
                backed_up.add(parts[-2])
            elif len(parts) >= 2 and parts[-1] == "rollout.jsonl":
                sid = parts[-2]
                if sid not in session_ids:
                    rollout_only.add(sid)
                session_ids.add(sid)

        def _merge_info(info: dict, entry: dict) -> None:
            """Fill missing entry fields from a session-info dict; export.json["info"]
            and the #7+ info.json overlay share the same shape."""
            if not entry["title"]:
                entry["title"] = info.get("title")
            if info.get("messageCount"):
                entry["message_count"] = max(entry["message_count"], int(info["messageCount"]))
            if not entry["created_at"]:
                time_field = info.get("time") or {}
                ts = info.get("createdAt") or time_field.get("created")
                if ts is not None:
                    entry["created_at"] = ts / 1000 if ts > 1e12 else ts
            if not entry["updated_at"]:
                time_field = info.get("time") or {}
                ts = info.get("updatedAt") or time_field.get("updated")
                if ts is not None:
                    entry["updated_at"] = ts / 1000 if ts > 1e12 else ts
            if not entry["agent"]:
                entry["agent"] = info.get("source_agent")

        def _needs_fallback(sid: str, entry: dict) -> bool:
            return (
                sid in sessions_only
                or not entry["title"]
                or not entry["agent"]
                or not entry["created_at"]
                or not entry["updated_at"]
                or not entry["message_count"]
            )

        async def _entry(sid: str) -> dict:
            entry = {
                "session_id": sid,
                "title": None,
                "message_count": 0,
                "created_at": None,
                "updated_at": None,
                "agent": None,
            }
            try:
                async with self._storage.open(f"recall/{uid}/{sid}/meta.json") as mf:
                    meta = json.loads(mf.read().decode("utf-8"))
                    entry["title"] = meta.get("title")
                    entry["message_count"] = meta.get("message_count", 0)
                    entry["created_at"] = meta.get("created_at")
                    entry["updated_at"] = meta.get("updated_at")
                    entry["agent"] = meta.get("agent")
            except Exception:
                pass  # meta missing/corrupt does not block listing, fields fallback to None
            # Sync-side backup info (KB-scale #7+ overlay): read whenever a backup exists,
            # not only when recall fields are missing - the backup title (opencode/zl
            # official, user-renamable) has authority over the recall-derived
            # first-captured-message title, which is sticky event noise (e.g. a pasted
            # terminal fragment or a "File edit: ..." event line).
            info = None
            backup_title = False
            if sid in backed_up or _needs_fallback(sid, entry):
                try:
                    async with self._storage.open(f"sessions/{uid}/{sid}/info.json") as inf:
                        info = json.loads(inf.read().decode("utf-8"))
                except Exception:
                    info = None
            if info:
                if info.get("title"):
                    entry["title"] = info["title"]
                    backup_title = True
                _merge_info(info, entry)
            # Fallback 2 (legacy sessions without info.json): full export.json info field;
            # MB-scale, so read only on missing fields - the same title authority applies
            # whenever this read happens anyway.
            if _needs_fallback(sid, entry):
                try:
                    async with self._storage.open(f"sessions/{uid}/{sid}/export.json") as ef:
                        export = json.loads(ef.read().decode("utf-8"))
                        export_info = export.get("info") or {}
                        # info.json is the fresher overlay; export.json title wins only
                        # when no info.json title was applied (legacy sessions)
                        if export_info.get("title") and not backup_title:
                            entry["title"] = export_info["title"]
                        _merge_info(export_info, entry)
                        if not entry["message_count"] and export.get("messages"):
                            entry["message_count"] = len(export["messages"])
                except Exception:
                    pass
            # Fallback 3 (filesystem sync): verbatim codex rollout normalized at read side
            if sid in rollout_only and _needs_fallback(sid, entry):
                try:
                    async with self._storage.open(f"sessions/{uid}/{sid}/rollout.jsonl") as rf:
                        from agentstore.rollout import rollout_session_summary

                        summary = rollout_session_summary(rf.read())
                except Exception:
                    summary = None
                if summary:
                    if not entry["title"]:
                        entry["title"] = summary.get("title")
                    if not entry["message_count"]:
                        entry["message_count"] = summary.get("message_count") or 0
                    if not entry["created_at"]:
                        entry["created_at"] = summary.get("created_at")
                    if not entry["updated_at"]:
                        entry["updated_at"] = summary.get("updated_at")
                    if not entry["agent"]:
                        entry["agent"] = summary.get("agent")
            return entry

        # Parallel per-session entry reads: each session costs 1-3 storage GETs, and a
        # sequential loop blows past the CLI timeout on remote object storage (190
        # sessions x ~200ms RTT measured 48.8s). 16-way concurrency keeps it ~seconds.
        sem = asyncio.Semaphore(16)

        async def _bounded(sid: str) -> dict:
            async with sem:
                return await _entry(sid)

        result = list(await asyncio.gather(*(_bounded(sid) for sid in sorted(session_ids))))
        result.sort(key=lambda s: (s["updated_at"] is None, s["updated_at"] or 0))
        return result
