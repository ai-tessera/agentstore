"""AgentStore consolidation service: idle batch infer episodic memories from raw sessions (p6)

Design decisions:
- Idle triggered: only run after consecutive idle_seconds of no session activity (does not compete with active user
sessions for gateway LLM)
- Rate-limited batch: at most batch_size sessions per window, with inter-session delay for LLM rate limiting
- Idempotent: state persisted to bucket (consolidation/state.json), skip by content_hash+prompt_version;
  prompt upgrade triggers re-inference; after max_retries failures, mark permanently failed, never block sync
- Audit: write audit/yyyy-mm-dd/<run>.json per run (S3 has no append, one object per run)
- Triple loss prevention: raw fully preserved for replay, prompt_version evolvable, degradation fully logged in audit
trail
"""

import asyncio
import base64
import hashlib
import json
import logging
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Any

from .episode import (
    CHUNK_SIZE,
    PROMPT_VERSION,
    build_prompt,
    clip_transcript,
    compose_memory_text,
    deduplicate_episodes,
    parse_episodes,
    split_transcript,
)
from .llm_client import AgentStoreConfig
from .profile import (
    PROFILE_PROMPT_VERSION,
    build_profile_prompt,
    classify_profile,
    entity_mentions,
    extract_speaker_counts,
    normalize_entity_key,
    parse_profile_output,
    profile_fingerprint,
    render_profile_text,
)
from .redaction import redact, redact_messages, redaction_enabled
from .rule import (
    DIRECTIVE_PROMPT,
    DIRECTIVE_PROMPT_VERSION,
    POLARITY_POSITIVE,
    RULE_PROMPT_VERSION,
    _make_single_rule_list,
    build_clusters,
    build_generalize_prompt,
    build_multi_generalize_prompt,
    cluster_fingerprint,
    cluster_polarity,
    compose_rule_text,
    multi_rule_fingerprint,
    parse_generalization,
    parse_multi_generalization,
    topic_overlap,
)
from .storage.read_cache import read_cached_with_etag, read_text_cached
from .usage import BudgetExceeded, S3BudgetExceeded, current_s3_scope, current_scope

logger = logging.getLogger(__name__)

RULES_V2_SCHEMA = 2
RULES_V2_SHARDS = 64
RULES_MEMBER_HASH_BYTES = 8
RULES_V2_PREFIX = "consolidation/rules-v2"
RULES_V2_MANIFEST = f"{RULES_V2_PREFIX}/manifest.json"
RULES_V1_PATH = "consolidation/rules-state.json"

DEFAULTS = {
    "enabled": True,
    "idle_seconds": 600,  # Continuous inactivity threshold
    "batch_size": 2,  # Max sessions per idle window
    "interval_seconds": 60,  # Detection interval
    # Idle backoff cap (F3): consecutive no-work rounds sleep exponentially
    # (interval * 2^streak) capped here; resets on sync-activity change or any work
    "idle_backoff_max_seconds": 600,
    "delay_seconds": 10,  # Inter-session delay (LLM rate limit)
    "max_retries": 3,  # Max per-session failures
    # Episodes pass master switch (default on; benchmark profile-only arms turn it off to
    # keep the memory pool free of episode noise — A/B isolation, pland #34)
    "episodes": {
        "enabled": True,
    },
    # Reasoning models burn tokens just thinking (measured: long transcripts exhaust
    # 2000 tokens on reasoning alone, leaving empty content); inference max_tokens
    # must be independent of mem0 horizon
    # inference default of 2000, leave enough thinking headroom
    "max_tokens": 16384,
    # Rule generalization (p6-s3 (v2)): runs alongside episode pass within the window;
    # deterministic gates first, LLM only does 1 text generalization per cluster
    "rules": {
        "enabled": True,
        "min_cluster": 3,  # Cluster threshold (same topic >= 3 to generalize)
        "similarity": 0.75,  # Embedding neighbor union-find merge threshold
        "anchor_df_ratio": 0.05,
        # Rare anchor DF cap ratio (prevent common anchors from gluing mega-clusters; cap=max(min_cluster, N*ratio))
        "top_k": 7,  # How many neighbors each episode retrieves for clustering
        "max_per_window": 2,  # Max clusters per window (rate limit, same philosophy as batch_size)
        "scene_gate": False,  # Scene gate (false=cross-project; safe only when neighbor_mode=keyword)
        "max_rules_per_cluster": 5,  # Max rules per cluster (>1 enables multi-rule per cluster prompt)
        "neighbor_mode": "keyword",
        # Neighbor source: "vector"=hybrid vector search, "keyword"=pure BM25 bag-of-words bucketing
        "bm25_k": 1.5,  # BM25 sigmoid normalization steepness (effective only when neighbor_mode="keyword")
        # Episode counter recount backstop: the gate reads a maintained per-device counter
        # instead of scanning the pool every round; recount (count_rows predicate pushdown)
        # self-heals drift from uncovered deletion paths (mem0 infer DELETE) at this interval
        "recount_interval_seconds": 86400,
    },
    # Task checkpoints (p7-s2): sessions with pending todos and stale beyond
    # tasks.idle_seconds produce "resume cards"; completed tasks (all todos done)
    # auto-delete their task card
    "tasks": {
        "enabled": True,
        "idle_seconds": 1800,  # Session stale for 30 min before considered interrupted (don't bother active sessions)
        "max_per_window": 2,
    },
    # Profile layer (phase 2, pland #34): per-entity persona pages distilled from flat
    # memories. DEFAULT OFF — enabled only on benchmark instances until the full A/B
    # validates (phase-1 same-pool traits diluted retrieval; profiles live in a separate
    # retrieval channel built by the bucketing increment).
    "profiles": {
        "enabled": False,
        "min_mentions": 3,  # Entity needs >= N fact memories mentioning its name
        "min_evidence": 2,  # Profile (vs candidate) needs >= N distinct supporting notes
        "max_memories": 50,  # Per-entity evidence cap (octop-style bound)
        "max_entities_per_round": 10,  # LLM cost brake per consolidation round
    },
    # Legacy redaction location (typed placeholders, agentstore/redaction.py). DEFAULT OFF:
    # top-level redaction.enabled is preferred and also covers memory writes and all LLM
    # egress; this key remains accepted as a backwards-compatible alias.
    "redaction": {
        "enabled": False,
    },
}


class ConsolidationService:
    """Consolidation service (runs in parallel with sync_service in same process)

    Multi-device coordination (global dimension):
    - Session-level distributed lock (consolidation/locks/{sid}.json, put_if_absent
      atomic create + TTL expiry takeover + read-back verify), prevents two devices
      from concurrently consolidating the same session producing duplicate episodes
    - state.json merge write uses read_with_etag/put_if_match optimistic CAS (3 retries),
      eliminating read-modify-write lost updates
    - In-process asyncio.Lock serialization (manual run vs idle loop cannot collide)

    Usage:
        svc = ConsolidationService(config, memory_service)
        svc.start()
        ...
        await svc.stop()
    """

    LOCK_TTL = 600
    # Lock TTL (seconds): covers worst-case LLM inference duration; crashed-device locks expire and can be taken over

    def __init__(self, config: AgentStoreConfig, memory_service, device_id: str | None = None):
        self._config = config
        self._service = memory_service  # Reuse _memory(mem0)/_storage/normalized uid
        self._storage = memory_service._storage
        self._uid = memory_service._canonical_user_id
        # Token usage tracker shared with the memory service (None → accounting/cap disabled)
        self._usage = getattr(memory_service, "_usage", None)
        cfg = {**DEFAULTS, **(getattr(config, "consolidation", {}) or {})}
        # Deep merge rules: overriding any single rules sub-param should not swallow other defaults
        cfg["rules"] = {**DEFAULTS["rules"], **cfg["rules"]}
        cfg["tasks"] = {**DEFAULTS["tasks"], **cfg["tasks"]}
        cfg["profiles"] = {**DEFAULTS["profiles"], **cfg.get("profiles", {})}
        cfg["episodes"] = {**DEFAULTS["episodes"], **cfg.get("episodes", {})}
        cfg["redaction"] = {**DEFAULTS["redaction"], **cfg.get("redaction", {})}
        self._enabled = cfg["enabled"]
        self._auto = cfg.get("auto", True)  # Idle auto loop; when false only manual trigger can fire
        self._idle_seconds = cfg["idle_seconds"]
        self._batch_size = cfg["batch_size"]
        self._interval = cfg["interval_seconds"]
        self._idle_backoff_max = cfg.get("idle_backoff_max_seconds", 600)
        self._delay = cfg["delay_seconds"]
        self._max_retries = cfg["max_retries"]
        self._max_tokens = cfg["max_tokens"]
        self._rules_cfg = cfg["rules"]
        self._tasks_cfg = cfg["tasks"]
        self._profiles_cfg = cfg["profiles"]
        self._episodes_cfg = cfg["episodes"]
        self._redact_enabled = redaction_enabled(config)
        self._device_id = device_id or self._load_device_id()
        # Episode counter (rules-gate delta awareness): pending deletions reported by
        # MemoryService hooks accumulate in-process and are folded into our per-device
        # bucket at the next round. Counter storage = state["ep_count_by_device"]
        # (device-authoritative merge, like sessions records); the gate reads the counter
        # instead of scanning the pool every round. Recount backstop self-heals drift.
        self._pending_ep_delta = 0
        register_hook = getattr(memory_service, "register_episode_delta_hook", None)
        if callable(register_hook):
            register_hook(self._accumulate_ep_delta)
        # Auto-capture counter (directives-gate delta awareness, F1): same pattern as the
        # episode counter above. Counter storage = state["ac_count_by_device"]; lets the
        # directives pass skip the per-round full-pool scan unless new captures arrived.
        self._pending_ac_delta = 0
        register_ac_hook = getattr(memory_service, "register_auto_capture_delta_hook", None)
        if callable(register_ac_hook):
            register_ac_hook(self._accumulate_ac_delta)
        self._run_lock = asyncio.Lock()
        # Real-time progress of ongoing run (in-memory, not persisted to state): trigger=manual/auto, phase, current
        # session, progress
        self._progress: dict | None = None
        self._touched_sids: set[str] = set()
        self._touched_rules: set[str] = set()
        self._touched_tasks: set[str] = set()
        self._touched_profiles: set[str] = set()
        # Legacy "rules" key of the main state.json pending drain into v2 shards
        # (refreshed by _load_state; drained on the next ensure/save)
        self._drained_legacy_rules: dict = {}
        # 2c: rules live in 64 CAS shards under consolidation/rules-v2/. Per-shard etags
        # let a rules round HEAD 64 tiny objects and GET only changed shards.
        self._rules_cache: dict | None = None
        self._rules_shard_cache: dict[int, dict] = {}
        self._rules_shard_etags: dict[int, str | None] = {}
        self._rules_manifest_present = False
        self._rules_migration_ok = True
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._llm = None

    def _accumulate_ep_delta(self, delta: int) -> None:
        """Episode delta hook (registered into MemoryService): deletions of episode-type
        memories accumulate here and are folded into our per-device counter bucket at the
        next consolidation round. In-process only; a restart before the fold loses the
        delta, healed by the periodic recount backstop."""
        self._pending_ep_delta += delta

    def _accumulate_ac_delta(self, delta: int) -> None:
        """Auto_capture delta hook (registered into MemoryService): deletions of
        auto_capture-type memories accumulate here and are folded into our per-device
        counter bucket at the next consolidation round. In-process only; a restart before
        the fold loses the delta, healed by the periodic recount backstop. Mirrors
        _accumulate_ep_delta."""
        self._pending_ac_delta += delta

    @staticmethod
    def _load_device_id() -> str:
        """Device identity: shared canonical loader (see agentstore.device_id), lock ownership tag"""
        from .device_id import load_device_id

        return load_device_id()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self):
        if not self._enabled:
            logger.info("Consolidation service disabled (consolidation.enabled=false)")
            return
        if self._auto:
            self._task = asyncio.create_task(self._run_loop())
            logger.info(
                f"Consolidation service started (idle threshold {self._idle_seconds}s, batch {self._batch_size}, interval {self._interval}s)"
            )
        else:
            logger.info(
                "Consolidation service started (manual trigger only; consolidation.auto=false, idle loop disabled)"
            )

    async def stop(self):
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    # ------------------------------------------------------------------
    # LLM client (lazy build, reuse config.llm gateway config)
    # ------------------------------------------------------------------

    def _get_llm(self):
        if self._llm is None:
            import openai

            llm_cfg = self._config.llm.get("config", {})
            self._llm = (
                openai.OpenAI(
                    base_url=llm_cfg.get("openai_base_url"),
                    api_key=llm_cfg.get("api_key"),
                    timeout=180.0,
                ),
                llm_cfg.get("model", "kimi-k3"),
                self._max_tokens,
            )
        return self._llm

    def _call_llm(self, prompt: str) -> str:
        if self._usage:
            self._usage.guard()  # raises BudgetExceeded pre-call; propagates to _batch_locked
        if self._redact_enabled:
            # Single chokepoint: all consolidation LLM egress (episodes/rules/directives/
            # tasks/profiles) passes through here.
            prompt, n_masked = redact(prompt)
            if n_masked:
                logger.info(f"redaction masked {n_masked} sensitive span(s) before LLM call")
        client, model, max_tokens = self._get_llm()
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "Your response must be pure JSON, no markdown fences or extra text."},
                {"role": "user", "content": prompt},
            ],
            max_tokens=max_tokens,
        )
        if self._usage and getattr(resp, "usage", None) is not None:
            # Scope attribution comes from the current_scope contextvar (set per pass; default "mem0_infer"
            # only labels the mem0 path — consolidation passes always set their own scope).
            self._usage.record(
                current_scope.get(),
                getattr(resp.usage, "prompt_tokens", 0) or 0,
                getattr(resp.usage, "completion_tokens", 0) or 0,
            )
        return resp.choices[0].message.content or ""

    async def _write_memory(self, **kwargs):
        """Write a consolidation card through MemoryService so redaction is applied
        consistently; fall back to direct mem0 add for lightweight test doubles."""
        add = getattr(self._service, "_mem0_add", None)
        if callable(add):
            return await add(kwargs)
        if self._redact_enabled and "messages" in kwargs:
            messages, n_masked = redact_messages(kwargs["messages"])
            if n_masked:
                kwargs["messages"] = messages
                logger.info(f"redaction masked {n_masked} sensitive span(s) before memory write")
        return await asyncio.to_thread(self._service._memory.add, **kwargs)

    # ------------------------------------------------------------------
    # Distributed lock (multi-device global coordination; put_if_absent atomic create + TTL + read-back verify)
    # ------------------------------------------------------------------

    def _lock_path(self, sid: str) -> str:
        return f"consolidation/locks/{sid}.json"

    async def _try_lock(self, sid: str) -> bool:
        """Try to acquire session lock.

        Got it / own stale lock / expired takeover -> True; active other-device lock -> False
        """
        path = self._lock_path(sid)
        now = time.time()
        content = json.dumps({"owner": self._device_id, "acquired_at": now, "expires_at": now + self.LOCK_TTL})
        if await self._storage.put_if_absent(path, content):
            return True
        try:
            async with self._storage.open(path) as f:
                lock = json.loads(f.read().decode("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            lock = {}
        if lock.get("owner") == self._device_id:
            return True  # Own stale lock (not properly released last time)
        if (lock.get("expires_at") or 0) > now:
            return False  # Active other-device lock
        # Expired lock takeover: overwrite write + read-back verify (last writer wins on S3 overwrite; exit if
        # read-back not self)
        await self._storage.store(path, content, overwrite=True)
        try:
            async with self._storage.open(path) as f:
                return json.loads(f.read().decode("utf-8")).get("owner") == self._device_id
        except (FileNotFoundError, json.JSONDecodeError):
            return False

    async def _unlock(self, sid: str):
        """Release session lock (only delete own lock; leave other/expired locks untouched)"""
        path = self._lock_path(sid)
        try:
            async with self._storage.open(path) as f:
                lock = json.loads(f.read().decode("utf-8"))
            if lock.get("owner") == self._device_id:
                await self._storage.remove(path)
        except (FileNotFoundError, json.JSONDecodeError):
            pass

    # ------------------------------------------------------------------
    # State & audit (persisted to S3 bucket; state merge write uses optimistic CAS to prevent multi-device lost updates)
    # ------------------------------------------------------------------

    async def _load_state(self) -> dict:
        try:
            state = json.loads(await read_text_cached(self._storage, "consolidation/state.json"))
        except (FileNotFoundError, json.JSONDecodeError):
            state = {"sessions": {}, "totals": {"runs": 0, "episodes": 0}}
        # 2c rules shards: rules persist in consolidation/rules-v2/shards/*.json (64 tiny
        # CAS objects). Nothing is read here -- idle rounds (no executed rules pass, no
        # status/gc query) never need rule bodies. Consumers call _ensure_rules_loaded().
        # The main file's legacy "rules" key is drained PERPETUALLY (old-version devices
        # may keep re-populating it with fat entries via their union-merge saves).
        legacy_rules = state.get("rules") or {}
        self._drained_legacy_rules = dict(legacy_rules)
        return state

    @staticmethod
    def _rule_shard_id(fp: str) -> int:
        try:
            return int(fp[:2], 16) & (RULES_V2_SHARDS - 1)
        except ValueError:
            return int(hashlib.sha256(fp.encode()).hexdigest()[:2], 16) & (RULES_V2_SHARDS - 1)

    @staticmethod
    def _rule_shard_path(shard_id: int) -> str:
        return f"{RULES_V2_PREFIX}/shards/{shard_id:02x}.json"

    @staticmethod
    def _hash_member(member_id: Any) -> str:
        return hashlib.sha256(str(member_id).encode()).digest()[:RULES_MEMBER_HASH_BYTES].hex()

    @classmethod
    def _member_hashes(cls, member_ids: list) -> list[str]:
        return sorted({cls._hash_member(m) for m in member_ids})

    @classmethod
    def _entry_member_set(cls, entry: dict) -> set[str]:
        hashes = entry.get("member_hashes")
        if hashes is not None:
            return set(hashes)
        return {cls._hash_member(m) for m in (entry.get("member_ids") or [])}

    @classmethod
    def _encode_rule_entry(cls, entry: dict) -> dict:
        out = dict(entry)
        hashes = out.pop("member_hashes", None)
        if hashes is None:
            legacy = out.pop("member_ids", None)
            hashes = cls._member_hashes(legacy) if legacy is not None else None
        if hashes is not None:
            raw = b"".join(bytes.fromhex(h) for h in sorted(set(hashes)))
            out["m"] = base64.b64encode(raw).decode("ascii")
        for key in ("text", "topic", "refs", "member_ids"):
            out.pop(key, None)
        return out

    @classmethod
    def _decode_rule_entry(cls, entry: dict) -> dict:
        out = dict(entry)
        encoded = out.pop("m", None)
        if encoded:
            try:
                raw = base64.b64decode(encoded, validate=True)
                if len(raw) % RULES_MEMBER_HASH_BYTES:
                    raise ValueError("member hash payload is not aligned")
                hashes = [
                    raw[i : i + RULES_MEMBER_HASH_BYTES].hex() for i in range(0, len(raw), RULES_MEMBER_HASH_BYTES)
                ]
            except (ValueError, TypeError):
                logger.warning("Ignoring corrupt rules-v2 member hash payload for %s", entry.get("rule_id"))
                hashes = []
        elif out.get("member_ids") is not None:
            hashes = cls._member_hashes(out.get("member_ids") or [])
        else:
            hashes = []
        for key in ("text", "topic", "refs", "member_ids"):
            out.pop(key, None)
        out["member_hashes"] = sorted(set(hashes))
        return out

    def _encode_shard_body(self, shard_id: int, rules: dict) -> str:
        body = {
            "schema": RULES_V2_SCHEMA,
            "shard": shard_id,
            "rules": {fp: self._encode_rule_entry(entry) for fp, entry in rules.items()},
        }
        return json.dumps(body, ensure_ascii=False, separators=(",", ":"))

    def _decode_shard_body(self, content: str) -> dict:
        data = json.loads(content)
        return {fp: self._decode_rule_entry(entry) for fp, entry in (data.get("rules") or {}).items()}

    async def _head_optional(self, path: str) -> str | None:
        try:
            return await self._storage.head_etag(path)
        except FileNotFoundError:
            return None

    async def _read_shard(self, shard_id: int) -> tuple[dict, str | None]:
        try:
            content, etag = await self._storage.read_with_etag(self._rule_shard_path(shard_id))
            return self._decode_shard_body(content), etag
        except (FileNotFoundError, json.JSONDecodeError):
            return {}, None

    async def _load_rule_shards(self) -> None:
        full: dict = {}
        for shard_id in range(RULES_V2_SHARDS):
            etag = await self._head_optional(self._rule_shard_path(shard_id))
            cached = self._rules_shard_cache.get(shard_id)
            if etag is not None and cached is not None and self._rules_shard_etags.get(shard_id) == etag:
                shard_rules = cached
            else:
                if etag is None:
                    shard_rules, etag = {}, None
                else:
                    shard_rules, etag = await self._read_shard(shard_id)
                self._rules_shard_cache[shard_id] = shard_rules
                self._rules_shard_etags[shard_id] = etag
            full.update(shard_rules)
        self._rules_cache = full

    async def _write_rule_shard(self, shard_id: int, touched: dict, drained: dict) -> bool:
        path = self._rule_shard_path(shard_id)
        for _ in range(3):
            try:
                content, etag = await self._storage.read_with_etag(path)
                remote = self._decode_shard_body(content)
            except (FileNotFoundError, json.JSONDecodeError):
                remote, etag = {}, None
            merged = {
                **{k: v for k, v in drained.items() if k not in remote},
                **remote,
                **touched,
            }
            body = self._encode_shard_body(shard_id, merged)
            if etag is None:
                if await self._storage.put_if_absent(path, body):
                    self._rules_shard_cache[shard_id] = merged
                    self._rules_shard_etags[shard_id] = await self._head_optional(path)
                    return True
                continue
            if merged == remote:
                self._rules_shard_cache[shard_id] = merged
                self._rules_shard_etags[shard_id] = etag
                return True
            ok, new_etag = await self._storage.put_if_match(path, body, etag)
            if ok:
                self._rules_shard_cache[shard_id] = merged
                self._rules_shard_etags[shard_id] = new_etag or None
                return True
        logger.warning("Rules v2 shard %02x merge write 3 collisions (self-heals next round)", shard_id)
        return False

    async def _ensure_manifest(self) -> bool:
        if await self._head_optional(RULES_V2_MANIFEST) is not None:
            return True
        body = json.dumps(
            {
                "schema": RULES_V2_SCHEMA,
                "shards": RULES_V2_SHARDS,
                "hash_bytes": RULES_MEMBER_HASH_BYTES,
                "created_at": time.time(),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            if await self._storage.put_if_absent(RULES_V2_MANIFEST, body):
                return True
            return await self._head_optional(RULES_V2_MANIFEST) is not None
        except Exception as e:
            logger.warning("Rules v2 manifest write failed: %s", e)
            return False

    async def _migrate_rule_shards(self, rules: dict) -> bool:
        groups: dict[int, dict] = {}
        for fp, entry in rules.items():
            groups.setdefault(self._rule_shard_id(fp), {})[fp] = entry
        ok = True
        for shard_id in range(RULES_V2_SHARDS):
            if not await self._write_rule_shard(shard_id, groups.get(shard_id, {}), {}):
                ok = False
        if not ok:
            return False
        if not await self._ensure_manifest():
            return False
        self._rules_cache = dict(rules)
        self._rules_manifest_present = True
        return True

    async def _ensure_rules_loaded(self, state: dict) -> None:
        """Load per-fp rules from 64 v2 CAS shards, or migrate v1/main legacy once.

        v2 shard files are tiny (~110KB avg at 4.2k fps); a HEAD per shard skips the body
        while unchanged. Legacy files are migration input only and stay untouched for
        rollback.
        """
        manifest_etag = await self._head_optional(RULES_V2_MANIFEST)
        if manifest_etag is None:
            legacy = state.get("rules") or {}
            v1_rules = {}
            try:
                content, _ = await self._storage.read_with_etag(RULES_V1_PATH)
                v1_rules = {
                    fp: self._decode_rule_entry(entry) for fp, entry in (json.loads(content).get("rules") or {}).items()
                }
            except (FileNotFoundError, json.JSONDecodeError):
                pass
            merged = {**legacy, **v1_rules}
            # Late callers (save/gc) already hold loaded/touched entries; a lost or not-yet-
            # written manifest must not drop them. Only touched entries overlay legacy here,
            # so v1 still wins over the main legacy key on first load.
            current = state.get("rules") or {}
            for fp in self._touched_rules:
                if fp in current:
                    merged[fp] = current[fp]
            if merged:
                self._rules_migration_ok = await self._migrate_rule_shards(merged)
            else:
                self._rules_migration_ok = True
                self._rules_cache = {}
                self._rules_shard_cache = {}
                self._rules_shard_etags = {}
            self._rules_manifest_present = await self._head_optional(RULES_V2_MANIFEST) is not None
            if self._rules_manifest_present:
                self._rules_migration_ok = True
            state["rules"] = dict(self._rules_cache or merged)
            return
        self._rules_manifest_present = True
        self._rules_migration_ok = True
        await self._load_rule_shards()
        full = self._rules_cache or {}
        # Perpetual drain: an old-version device can still re-populate the main legacy key.
        # Fill only absent fps so canonical v2 entries always win.
        legacy = state.get("rules") or {}
        drained = {fp: entry for fp, entry in legacy.items() if fp not in full and fp not in self._touched_rules}
        if drained:
            by_shard: dict[int, dict] = {}
            for fp, entry in drained.items():
                by_shard.setdefault(self._rule_shard_id(fp), {})[fp] = entry
            for shard_id, entries in by_shard.items():
                await self._write_rule_shard(shard_id, {}, entries)
            full = {**drained, **full}
            self._rules_cache = full
        current = state.get("rules") or {}
        for fp in self._touched_rules:
            if fp in current:
                full[fp] = current[fp]
        self._rules_cache = full
        state["rules"] = dict(full)

    async def _save_rules_split(self, state: dict) -> bool:
        """Persist touched + drained rules to 64 v2 shards via per-shard union CAS.

        A shard write failure returns False so _save_state keeps the main legacy key for
        self-heal. Partial shard writes are safe: every touched entry is idempotent.
        """
        if self._touched_rules or self._drained_legacy_rules:
            await self._ensure_rules_loaded(state)
        if not self._rules_migration_ok:
            # Never create the v2 manifest while a legacy shard is still missing: a manifest
            # would make future loads ignore the untouched legacy file. Keep main legacy so
            # the next round retries the full migration.
            self._rules_cache = None
            self._rules_shard_cache.clear()
            self._rules_shard_etags.clear()
            return False
        touched = {fp: state["rules"][fp] for fp in self._touched_rules if fp in state.get("rules", {})}
        body_rules = {**self._drained_legacy_rules, **touched}
        if not body_rules:
            return True
        touched_by_shard: dict[int, dict] = {}
        drained_by_shard: dict[int, dict] = {}
        for fp, entry in touched.items():
            touched_by_shard.setdefault(self._rule_shard_id(fp), {})[fp] = entry
        for fp, entry in self._drained_legacy_rules.items():
            drained_by_shard.setdefault(self._rule_shard_id(fp), {})[fp] = entry
        ok = True
        for shard_id in sorted(set(touched_by_shard) | set(drained_by_shard)):
            if not await self._write_rule_shard(
                shard_id,
                touched_by_shard.get(shard_id, {}),
                drained_by_shard.get(shard_id, {}),
            ):
                ok = False
        if not ok:
            # Invalidate the shard cache too: state entries are the same objects mutated in
            # place by flows like alias/status; a surviving cache would serve unpersisted
            # mutations after the next HEAD-only load.
            self._rules_cache = None
            self._rules_shard_cache.clear()
            self._rules_shard_etags.clear()
            return False
        if not await self._ensure_manifest():
            return False
        if self._rules_cache is None:
            self._rules_cache = {}
        self._rules_cache.update(body_rules)
        return True

    async def _save_state(self, state: dict):
        """Merge write (global dimension): read remote -> merge locally-touched records -> CAS write back (3 retries)

        Each sid record is authoritatively written by the device that processed it; totals use max as an approximate
        non-loss approach (approximate under multi-device concurrency, exact in single-device scenarios).

        2c: rules entries no longer live in this file -- they are union-written to 64
        consolidation/rules-v2 shards FIRST (crash-safe: shard success before the main
        wipe; a failed shard write keeps the main legacy rules so nothing is lost). The main
        file always writes rules:{} on success; old-version devices re-populating the legacy
        key are perpetually re-drained on our next load/save.
        """
        rules_split_ok = await self._save_rules_split(state)
        body_state = {
            "sessions": {sid: state["sessions"][sid] for sid in self._touched_sids if sid in state.get("sessions", {})},
            "tasks": {sid: state["tasks"][sid] for sid in self._touched_tasks if sid in state.get("tasks", {})},
            "profiles": {k: state["profiles"][k] for k in self._touched_profiles if k in state.get("profiles", {})},
            "profile_roster": state.get("profile_roster"),
            "totals": state.get("totals", {}),
            "last_run": state.get("last_run"),
            "last_trigger": state.get("last_trigger"),
            # Directive window rotation cursor (scalar, latest run authoritative, same semantics as last_trigger)
            "directive_window_cursor": state.get("directive_window_cursor"),
            # Episode counter: only our own bucket is written (device-authoritative; other
            # devices' buckets come from the remote side of the merge)
            "ep_count_by_device": (
                {self._device_id: state["ep_count_by_device"][self._device_id]}
                if state.get("ep_count_by_device") is not None and self._device_id in state["ep_count_by_device"]
                else None
            ),
            "last_ep_recount": state.get("last_ep_recount"),
            # Gate baseline (episode count at last executed rules pass): scalar, max-merge
            # like last_run -- single-device exact, multi-device approximate
            "rules_episode_count": state.get("rules_episode_count"),
            # Auto-capture counter (directives gate, F1): same merge semantics as
            # ep_count_by_device (device-authoritative buckets)
            "ac_count_by_device": (
                {self._device_id: state["ac_count_by_device"][self._device_id]}
                if state.get("ac_count_by_device") is not None and self._device_id in state["ac_count_by_device"]
                else None
            ),
            "last_ac_recount": state.get("last_ac_recount"),
            # Directives gate baseline (auto_capture count at last executed directives pass):
            # scalar max-merge like rules_episode_count
            "directives_ac_count": state.get("directives_ac_count"),
        }
        for _ in range(3):
            try:
                content, etag = await read_cached_with_etag(self._storage, "consolidation/state.json")
                remote = json.loads(content)
            except (FileNotFoundError, json.JSONDecodeError):
                remote, etag = {"sessions": {}, "totals": {}}, None
            local_newer = (body_state["last_run"] or 0) >= (remote.get("last_run") or 0)
            merged = {
                "sessions": {**remote.get("sessions", {}), **body_state["sessions"]},
                # 2c: rules persist in v2 shards; entries drained at load-time or
                # touched this round are wiped from the main key. Remote entries we did NOT
                # see at load (e.g. written by an old-version device between our load and
                # this CAS -- F1 race) are PRESERVED here and drained on the next load
                # instead of being silently lost. A failed split write preserves everything.
                "rules": (
                    {
                        k: v
                        for k, v in remote.get("rules", {}).items()
                        if k not in self._drained_legacy_rules and k not in self._touched_rules
                    }
                    if rules_split_ok
                    else remote.get("rules", {})
                ),
                "tasks": {**remote.get("tasks", {}), **body_state["tasks"]},
                "profiles": {**remote.get("profiles", {}), **body_state["profiles"]},
                # Roster cache is a pure function of the recall layout; latest run authoritative
                "profile_roster": (
                    body_state["profile_roster"]
                    if local_newer and body_state["profile_roster"] is not None
                    else remote.get("profile_roster", body_state["profile_roster"])
                ),
                "totals": {
                    k: max(remote.get("totals", {}).get(k, 0), body_state["totals"].get(k, 0))
                    for k in ("runs", "episodes", "rules", "tasks_active")
                },
                "last_run": max(remote.get("last_run") or 0, body_state["last_run"] or 0),
                # last_trigger follows the latest run (larger last_run is authoritative)
                "last_trigger": body_state["last_trigger"] if local_newer else remote.get("last_trigger"),
                # Rotation cursor same logic: latest run authoritative; default (old state / other-device old version)
                # does not overwrite existing remote value
                "directive_window_cursor": (
                    body_state["directive_window_cursor"]
                    if local_newer and body_state["directive_window_cursor"] is not None
                    else remote.get("directive_window_cursor", body_state["directive_window_cursor"])
                ),
                # Episode counter merge: per-device authoritative buckets (own key from body,
                # other devices' keys preserved from remote); None body = never initialized
                # locally, keep remote untouched
                "ep_count_by_device": (
                    {**(remote.get("ep_count_by_device") or {}), **body_state["ep_count_by_device"]}
                    if body_state["ep_count_by_device"] is not None
                    else remote.get("ep_count_by_device")
                ),
                # Recount schedule scalar: approximate max-merge (each device's recount
                # cadence is self-scheduled; drift between devices is harmless)
                "last_ep_recount": max(remote.get("last_ep_recount") or 0, body_state["last_ep_recount"] or 0),
                "rules_episode_count": max(
                    remote.get("rules_episode_count") or 0, body_state["rules_episode_count"] or 0
                ),
                # Auto-capture counter merge (F1): per-device authoritative buckets, same as
                # ep_count_by_device; scalars approximate max-merge
                "ac_count_by_device": (
                    {**(remote.get("ac_count_by_device") or {}), **body_state["ac_count_by_device"]}
                    if body_state["ac_count_by_device"] is not None
                    else remote.get("ac_count_by_device")
                ),
                "last_ac_recount": max(remote.get("last_ac_recount") or 0, body_state["last_ac_recount"] or 0),
                "directives_ac_count": max(
                    remote.get("directives_ac_count") or 0, body_state["directives_ac_count"] or 0
                ),
            }
            body = json.dumps(merged, ensure_ascii=False, indent=2)
            if etag is None:
                if await self._storage.put_if_absent("consolidation/state.json", body):
                    return
                continue  # Another device pre-created -> re-read and merge
            ok, _ = await self._storage.put_if_match("consolidation/state.json", body, etag)
            if ok:
                return
        logger.warning("State merge write 3 collisions (this run's records self-heal next run)")

    async def _write_audit(self, record: dict):
        day = datetime.now(UTC).strftime("%Y-%m-%d")
        key = f"audit/{day}/{int(time.time())}-{record.get('session_id', 'run')}.json"
        await self._storage.store(key, json.dumps(record, ensure_ascii=False, indent=2), overwrite=True)

    # ------------------------------------------------------------------
    # Pending session discovery
    # ------------------------------------------------------------------

    async def _read_export(self, sid: str) -> dict | None:
        # Sync backup: assembled checkpoint + post-checkpoint deltas (#7). Reading the
        # raw export.json alone would silently miss the delta tail; assembly keeps the
        # consolidation hash gate observing the true latest state (no re-merge churn).
        from agentstore.session_export import assemble as assemble_session_export

        record = await assemble_session_export(self._storage, self._uid, sid)
        if record is not None:
            return record
        # Fallback: recall track (import/plugin-written sessions without sync backup).
        # Sync's rich export always wins when present; recall synthesis covers
        # codex/manual imports that never pass through the sync service (pland #38).
        try:
            async with self._storage.open(f"recall/{self._uid}/{sid}/messages.json") as f:
                recall = json.loads(f.read().decode("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            recall = None
        if recall is not None:
            msgs = recall.get("messages") if isinstance(recall, dict) else None
            if isinstance(msgs, list):
                return {
                    "info": {"directory": recall.get("directory") or ""} if isinstance(recall, dict) else {},
                    "messages": [
                        {"info": {"role": m.get("role")}, "parts": [{"type": "text", "text": m.get("content") or ""}]}
                        for m in msgs
                        if isinstance(m, dict) and m.get("role")
                    ],
                }
        # Fallback 2 (filesystem sync): verbatim codex rollout, normalized at read side
        # (tool-call evidence preserved as tool parts — episode fidelity, §7.5)
        try:
            async with self._storage.open(f"sessions/{self._uid}/{sid}/rollout.jsonl") as f:
                data = f.read()
        except FileNotFoundError:
            return None
        from agentstore.rollout import rollout_to_export

        return rollout_to_export(data)

    async def _list_cursor_paths(self) -> list[str]:
        """All sync cursor files: sync/cursor.json (idx 0 legacy) + sync/cursor-{idx}.json (multi-target)"""
        paths = ["sync/cursor.json"]
        try:
            for f in await self._storage.list_files("sync", recursive=False):
                name = f.rsplit("/", 1)[-1]
                if name.startswith("cursor-") and name.endswith(".json"):
                    paths.append(f"sync/{name}" if "/" not in f else f)
        except Exception:
            pass
        # De-dup while preserving order
        seen, out = set(), []
        for p in paths:
            if p not in seen:
                seen.add(p)
                out.append(p)
        return out

    @staticmethod
    def _content_hash(export_data: dict) -> str:
        payload = json.dumps(export_data.get("messages", []), ensure_ascii=False, sort_keys=True)
        return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]

    async def _pending_sessions(self, state: dict) -> list[tuple[str, int]]:
        """Return [(session_id, updated)]: sessions synced but not consolidated by content(updated)/prompt_version

        Use cursor.updated for cheap change detection (OpenCode only bumps updated for new messages),
        avoiding full export.json download every status/cycle check; content hash computed only on actual consolidation.
        Multi-target cursors: sync/cursor.json (idx 0) + sync/cursor-{idx}.json merged (api targets +
        codex filesystem target, all keyed by sid).
        """
        cursor: dict = {}
        for path in await self._list_cursor_paths():
            try:
                cursor.update(json.loads(await read_text_cached(self._storage, path)))
            except (FileNotFoundError, json.JSONDecodeError):
                continue
        if not cursor:
            return []
        pending = []
        for sid, cur in sorted(cursor.items()):
            updated = cur.get("updated", 0)
            rec = (state.get("sessions") or {}).get(sid) or {}
            # Content unchanged, prompt not upgraded, and last success -> skip; retries exceeded limit, content/prompt
            # unchanged -> permanently skip
            if (
                rec.get("updated") == updated
                and rec.get("prompt_version") == PROMPT_VERSION
                and rec.get("status") == "done"
            ):
                continue
            if (
                rec.get("updated") == updated
                and rec.get("prompt_version") == PROMPT_VERSION
                and rec.get("status") == "failed"
                and rec.get("retries", 0) >= self._max_retries
            ):
                continue
            pending.append((sid, updated))
        return pending

    async def _last_activity_ts(self) -> float:
        """Latest session activity time (max updated across all sync cursors, ms->s)"""
        latest = 0
        for path in await self._list_cursor_paths():
            try:
                cursor = json.loads(await read_text_cached(self._storage, path))
            except (FileNotFoundError, json.JSONDecodeError):
                continue
            latest = max(latest, max(((v.get("updated") or 0) for v in cursor.values()), default=0))
        return latest / 1000.0 if latest > 1e12 else float(latest)

    # ------------------------------------------------------------------
    # Single session consolidation
    # ------------------------------------------------------------------

    async def _consolidate_one(self, sid: str, updated: int, state: dict) -> dict:
        """Consolidate one session -> episodes ingested. Returns audit record."""
        current_scope.set("episodes")  # usage attribution (propagates into to_thread calls)
        export_data = await self._read_export(sid)
        chash = self._content_hash(export_data)
        info = export_data.get("info", {})
        scene = info.get("directory") or "unknown project"
        occurred_ms = (info.get("time") or {}).get("updated") or (info.get("time") or {}).get("created") or 0
        occurred_at = occurred_ms / 1000.0 if occurred_ms > 1e12 else float(occurred_ms or time.time())
        date = datetime.fromtimestamp(occurred_at, tz=UTC).strftime("%Y-%m-%d")
        export_s3_path = (
            f"s3://{self._storage._bucket}/sessions/{self._uid}/{sid}/export.json"
            if hasattr(self._storage, "_bucket")
            else f"sessions/{self._uid}/{sid}/export.json"
        )

        transcript = clip_transcript(export_data)
        audit = {
            "session_id": sid,
            "hash": chash,
            "prompt_version": PROMPT_VERSION,
            "transcript_chars": len(transcript),
            "ts": time.time(),
        }

        if not transcript.strip():
            audit.update(status="skipped", reason="transcript is empty (no text/tool effective content)", episodes=0)
            self._mark(state, sid, updated, chash, "done", 0)
            return audit

        # LLM consolidation (p8: split long transcripts into chunks, consolidate per-chunk then deduplicate and merge)
        episodes, err = [], None
        chunks = split_transcript(transcript) if len(transcript) > CHUNK_SIZE else None
        if chunks and len(chunks) > 1:
            audit["chunks"] = len(chunks)
            all_episodes: list[dict] = []
            for ci, chunk in enumerate(chunks):
                for attempt in (1, 2):
                    try:
                        output = await asyncio.to_thread(self._call_llm, build_prompt(chunk))
                    except BudgetExceeded:
                        raise  # Budget gate must not be swallowed as a generic LLM failure (would burn retries)
                    except Exception:
                        continue  # Single chunk LLM failure does not affect other chunks
                    chunk_eps, e2 = parse_episodes(output)
                    if e2 is None:
                        for ep in chunk_eps:
                            ep.setdefault("_chunk", ci)
                        all_episodes.extend(chunk_eps)
                        break
            episodes = deduplicate_episodes(all_episodes)
            if not episodes:
                err = "all chunks failed to consolidate or no events worth preserving"
        else:
            for attempt in (1, 2):
                try:
                    output = await asyncio.to_thread(self._call_llm, build_prompt(transcript))
                except BudgetExceeded:
                    raise
                except Exception as e:
                    err = f"LLM call failed: {e}"
                    break
                episodes, err = parse_episodes(output)
                if err is None:
                    break
        if err:
            rec = (state.get("sessions") or {}).get(sid) or {}
            retries = rec.get("retries", 0) + 1
            audit.update(status="failed", reason=err, attempt=retries, episodes=0)
            self._mark(state, sid, updated, chash, "failed" if retries >= self._max_retries else "retry", 0, retries)
            return audit

        # Re-consolidation dedup: when session content changes or prompt upgrades trigger re-inference,
        # first delete old episodes for that session (otherwise old and new versions of the same event
        # coexist and pollute recall). mem0 has no batch delete, delete one by one.
        # A non-done mark (retry/failed) also forces replacement: failure marks rewrite
        # rec.updated/prompt_version to the CURRENT version without touching stored episodes
        # (:787), so version equality no longer proves the stored episodes belong to this
        # version -- only a clean "done" mark does.
        rec = (state.get("sessions") or {}).get(sid) or {}
        if rec and (
            rec.get("updated") != updated or rec.get("prompt_version") != PROMPT_VERSION or rec.get("status") != "done"
        ):
            old_eps = await self._service.get_session_episodes(self._uid, sid)
            for old in old_eps:
                await self._service.delete_memory(old["id"])
            if old_eps:
                audit["replaced"] = len(old_eps)

        # Ingest episodes (infer=False direct write: text already consolidated, no Mem0 secondary processing)
        created = 0
        new_cards: list[dict] = []
        for idx, ep in enumerate(episodes):
            metadata = {
                "type": "episode",
                "goal": ep["goal"],
                "outcome": ep["outcome"],
                "scene": scene,
                "occurred_at": occurred_at,
                "session_id": sid,
                "episode_index": idx,
                "refs": [export_s3_path],
                "source": "consolidation",
            }
            if ep.get("lesson"):
                metadata["lesson"] = ep["lesson"]
            add_result = await self._write_memory(
                messages=[{"role": "user", "content": compose_memory_text(ep, scene, date)}],
                user_id=self._uid,
                infer=False,
                metadata=metadata,
            )
            results = add_result.get("results", [])
            # Count by mem0 actual returned count (never unconditional increment; write counts must be honest)
            created += len(results)
            new_cards.extend({"id": r["id"], "memory": r.get("memory", "")} for r in results if r.get("id"))
        # Batch auto-tagging for the new episode cards (1 LLM call per session; degrades to no tags)
        await self._tag_new_cards(new_cards)

        audit.update(
            status="done" if created else "skipped",
            reason="" if created else "no events worth preserving",
            episodes=created,
        )
        self._mark(state, sid, updated, chash, "done", created)
        return audit

    def _mark(self, state: dict, sid: str, updated: int, chash: str, status: str, episodes: int, retries: int = 0):
        state.setdefault("sessions", {})[sid] = {
            "updated": updated,
            "hash": chash,
            "prompt_version": PROMPT_VERSION,
            "status": status,
            "episodes": episodes,
            "retries": retries,
            "updated_at": time.time(),
            "device_id": self._device_id,
        }
        self._touched_sids.add(sid)

    async def _tag_new_cards(self, cards: list[dict]) -> None:
        """Batch auto-tag newly written managed cards (episode/rule); degrades to no tags
        on failure — tagging never blocks the card write path (same pattern as add_messages).
        cards: [{"id": ..., "memory": text, ("tags": [...existing manual tags])}]"""
        if not cards:
            return
        try:
            auto_tags = await self._service._suggest_tags([c["memory"] for c in cards])
            for c, auto in zip(cards, auto_tags):
                merged = sorted(set(c.get("tags") or []) | set(auto))
                if merged:
                    try:
                        update = getattr(self._service, "update_memory", None)
                        if callable(update):
                            await update(c["id"], metadata={"tags": merged})
                        else:
                            meta = {"tags": merged}
                            if getattr(self, "_redact_enabled", False):
                                meta, n_masked = redact_messages(meta)
                                if n_masked:
                                    logger.info(f"redaction masked {n_masked} sensitive span(s) before memory write")
                            await asyncio.to_thread(self._service._memory.update, c["id"], None, meta)
                    except Exception:
                        continue  # Boundary cases like card already sweep-deleted, skip that entry
        except Exception as e:
            logger.debug(f"managed card tagging degraded (no tags): {e}")

    # ------------------------------------------------------------------
    # Rule generalization (p6-s3 (v2)): episodes -> same-topic clusters -> rules
    # ------------------------------------------------------------------

    async def _rules_pass(self, state: dict, max_window: int | None = None, memories=None) -> dict:
        """Rule generalization pass: embedding clustering -> deterministic gates -> at most 1 LLM generalization per cluster ->
        type:rule ingest

        Deterministic gates (pure rules, no LLM, aligned with octop 6.2 clear-separation philosophy):
        cluster >= min_cluster, same polarity (mixed clusters rejected: contradictory evidence not generalized), fingerprint
        idempotent,
        existing rules merge refs (generational write: delete old rules + same-text new refs rewrite, infer=False zero LLM).
        Cross-device: global rules lock (placeholder sid "__rules__" reuses session lock mechanism).

        Incremental gate: rules pass only runs when episode count has grown by >= min_cluster since last rules pass.
        Without this gate, the per-cycle max_per_window=2 pacing + fingerprint churn from daily new episodes causes
        O(100-300) passes/day with full re-clustering each time, yielding few net-new rules per million prompt tokens spent.

        max_window: per-pass cluster limit (None = unlimited, default from config).
        memories: pre-fetched get_all_memories result (avoids duplicate fetch when caller already has it).
        """
        current_scope.set("rules")  # usage attribution
        if not self._rules_cfg.get("enabled"):
            return {"ran": False, "reason": "rule generalization disabled"}
        if not await self._try_lock("__rules__"):
            return {"ran": False, "reason": "another device is generalizing rules"}
        try:
            if memories is not None:
                all_mem = memories
            else:
                all_mem = await self._service.get_all_memories(self._uid)
            ep_by_id = {}
            for m in all_mem.results:
                meta = m.metadata or {}
                if meta.get("type") == "episode" and meta.get("goal") and meta.get("outcome"):
                    ep_by_id[m.id] = {
                        "id": m.id,
                        "memory": m.memory,
                        "goal": meta["goal"],
                        "outcome": meta["outcome"],
                        "lesson": meta.get("lesson", ""),
                        "scene": meta.get("scene", ""),
                    }
            min_cluster = self._rules_cfg.get("min_cluster", 3)
            max_rules = self._rules_cfg.get("max_rules_per_cluster", 1)
            if len(ep_by_id) < min_cluster:
                return {"ran": False, "reason": f"insufficient episodes ({len(ep_by_id)}<{min_cluster})"}

            # Async prefetch all neighbors (1 search per episode: local embedding zero LLM), then pure-function cluster
            neighbor_map: dict[str, list] = {}
            top_k = self._rules_cfg.get("top_k", 7)
            neighbor_mode = self._rules_cfg.get("neighbor_mode", "keyword")
            search_mode = "keyword" if neighbor_mode == "keyword" else None
            bm25_k = self._rules_cfg.get("bm25_k", 1.5)
            scene_gate = self._rules_cfg.get("scene_gate", False)
            # Safety gate: vector mode + scene gate off -> cross-project megacluster. BM25 natural bucketing is
            # unaffected.
            if (not scene_gate) and neighbor_mode != "keyword":
                logger.warning(
                    "Cross-project clustering (scene_gate=false) in vector neighbor mode causes megaclusters; "
                    "recommend neighbor_mode=keyword to enable BM25 bucketing"
                )
            for eid, ep in ep_by_id.items():
                res = await self._service.search_memory(
                    ep["memory"],
                    self._uid,
                    top_k=top_k,
                    filters={"AND": [{"type": "episode"}]},
                    search_mode=search_mode,
                    bm25_k=bm25_k,
                )
                neighbor_map[eid] = [(r.id, r.score or 0.0) for r in res.results if r.id != eid]
            cluster_input = [{"id": e["id"], "text": e["memory"], "scene": e["scene"]} for e in ep_by_id.values()]
            clusters = build_clusters(
                cluster_input,
                lambda eid: neighbor_map.get(eid, []),
                self._rules_cfg.get("similarity", 0.75),
                min_cluster,
                scene_gate=scene_gate,
                anchor_df_ratio=self._rules_cfg.get("anchor_df_ratio", 0.05),
            )

            await self._ensure_rules_loaded(state)
            rules_state = state.setdefault("rules", {})
            out = {"ran": True, "clusters": len(clusters), "generalized": 0, "merged": 0, "skipped": []}
            for member_ids in clusters[
                : max_window if max_window is not None else self._rules_cfg.get("max_per_window", 2)
            ]:
                cluster_eps = [ep_by_id[i] for i in member_ids]
                fp = cluster_fingerprint(member_ids)
                if fp in rules_state and max_rules <= 1:
                    out["skipped"].append({"fingerprint": fp, "reason": "fingerprint hit (idempotent skip)"})
                    continue
                # Existing rule merge (single-rule path only; multi-rule already has per-item multi_fp idempotent)
                if max_rules <= 1:
                    member_hashes = set(self._member_hashes(member_ids))
                    donors = [
                        k
                        for k, v in rules_state.items()
                        if v.get("status") != "superseded" and len(member_hashes & self._entry_member_set(v)) >= 2
                    ]
                    if donors:
                        donors.sort(key=lambda k: rules_state[k].get("created_at") or 0)
                        donor = rules_state[donors[0]]
                        # Slim state (2a): text/topic/refs are no longer stored in state;
                        # re-fetch donor payloads BEFORE any destructive step (fail-closed:
                        # a failed re-fetch skips the merge so the old rule survives intact).
                        payloads = {}
                        for d in donors:
                            p = await self._fetch_rule_payload(rules_state[d]["rule_id"])
                            if p is None or not p["text"]:
                                out["skipped"].append(
                                    {
                                        "fingerprint": fp,
                                        "reason": f"donor {d[:8]} payload re-fetch failed, merge deferred to next round",
                                    }
                                )
                                payloads = None
                                break
                            payloads[d] = p
                        if payloads is None:
                            continue
                        merged_refs = sorted(set().union(*(set(payloads[d]["refs"]) for d in donors)) | set(member_ids))
                        try:
                            await self._service.delete_memory(donor["rule_id"])
                        except Exception as e:
                            logger.warning(
                                "rule generational write: donor %s delete failed (%s), keeping old rule for next round retry",
                                donors[0][:8],
                                e,
                            )
                            out["skipped"].append({"fingerprint": fp, "reason": f"donor delete failed: {e}"})
                            continue
                        add_result = await self._write_memory(
                            messages=[{"role": "user", "content": payloads[donors[0]]["text"]}],
                            user_id=self._uid,
                            infer=False,
                            metadata={
                                "type": "rule",
                                "polarity": donor["polarity"],
                                "topic": payloads[donors[0]]["topic"],
                                "refs": merged_refs,
                                "prompt_version": RULE_PROMPT_VERSION,
                                "source": "consolidation-rule",
                            },
                        )
                        created = add_result.get("results", [])
                        if not created:
                            out["skipped"].append({"fingerprint": fp, "reason": "generational write failed"})
                            continue
                        await self._tag_new_cards(
                            [
                                {"id": c["id"], "memory": c.get("memory", payloads[donors[0]]["text"])}
                                for c in created
                                if c.get("id")
                            ]
                        )
                        for d in donors[1:]:
                            try:
                                await self._service.delete_memory(rules_state[d]["rule_id"])
                            except Exception:
                                pass
                        for d in donors:
                            rules_state[d]["status"] = "superseded"
                            rules_state[d]["superseded_by"] = fp
                            self._touched_rules.add(d)
                        rules_state[fp] = self._slim_rule_entry(
                            created[0]["id"], member_ids, RULE_PROMPT_VERSION, donor["polarity"]
                        )
                        self._touched_rules.add(fp)
                        out["merged"] += 1
                        continue
                # Polarity gate: mixed clusters rejected (contradictory evidence not generalized; wrong memory > status
                # quo)
                polarity = cluster_polarity(cluster_eps)
                if polarity is None:
                    out["skipped"].append({"fingerprint": fp, "reason": "mixed polarity cluster rejected"})
                    continue
                if max_rules > 1:
                    logger.info("Multi-rule path: cluster_size=%d, max_rules=%d", len(member_ids), max_rules)
                    await self._generalize_multi(out, rules_state, cluster_eps, polarity, member_ids, fp, min_cluster)
                    continue
                await self._generalize_one(out, rules_state, cluster_eps, polarity, member_ids, fp)
            if out["generalized"] or out["merged"]:
                state.setdefault("totals", {"runs": 0, "episodes": 0})
                state["totals"]["rules"] = len(rules_state)
            return out
        finally:
            await self._unlock("__rules__")

    async def _write_rule_persistently(
        self,
        text: str,
        polarity: str,
        rule: dict,
        member_ids: list,
        fp: str,
        out: dict,
        rules_state: dict,
        source: str = "consolidation-rule",
        prompt_version: str = RULE_PROMPT_VERSION,
    ) -> bool:
        """Write a single rule to mem0 and update rules_state.

        1. First dedup in mem0 (three criteria, increasing evidence strength), hit -> directly attach to rules_state:
           - Text level: memory identical (cross-cluster verbatim duplicate);
           - Fingerprint level: metadata.fingerprint equal (same cluster same topic deterministic regeneration);
           - Coverage level: refs ∩ member_ids >= 2 and topic character overlap >= 0.6——
             Measured: duplicate pairs topic overlap >= 0.625, different rules in same cluster <= 0.5, perfectly separated;
             Deliberately no vector score threshold: mem0 hybrid scoring pipeline (score_and_rank outputs
             combined=(semantic+bm25+entity)/max_possible) is a different scale from cosine score,
             thresholds are not portable. refs threshold prevents cross-cluster wrong absorption; topic threshold prevents
             same-cluster wrong absorption (e5 is overconfident on same-domain text,
             "output sharding" vs "knowledge graph generation rule" cosine reached 0.97).
        2. If write fails (content already exists etc.), also dedup then re-attach.
        3. If both steps fail, count as skipped, do not raise exception.

        Note: dedup must use search_memory (filters normalized): mem0 native search
        rejects top-level user_id keyword (ValueError), and filters top-level must be flattened user_id,
        user_id in nested AND not recognized——direct _memory.search silently returns empty.
        """
        if fp in rules_state:
            out["merged"] += 1
            return True
        refs = rule.get("refs", sorted(member_ids))
        topic = rule.get("topic") or ""
        member_set = set(member_ids)

        def _absorb_level(hit) -> "str | None":
            md = hit.metadata or {}
            if md.get("type") != "rule":
                return None
            if hit.memory == text:
                return "text"
            if md.get("fingerprint") == fp:
                return "fingerprint"
            if len(member_set & set(md.get("refs") or [])) >= 2 and topic_overlap(md.get("topic") or "", topic) >= 0.6:
                return "coverage"
            return None

        def _register(hit, level: str) -> bool:
            rules_state[fp] = self._slim_rule_entry(hit.id, member_ids, prompt_version, polarity)
            self._touched_rules.add(fp)
            out.setdefault("deduped_from_store", 0)
            out["deduped_from_store"] += 1
            logger.info("Rule already exists in vector store (%s): topic=%s id=%s", level, rule["topic"], hit.id)
            return True

        async def _search_candidates() -> list:
            res = await self._service.search_memory(
                text,
                user_id=self._uid,
                top_k=5,
                filters={"AND": [{"type": "rule"}, {"polarity": polarity}]},
            )
            return res.results or []

        try:
            candidates = await _search_candidates()
        except Exception:
            candidates = []
        for hit in candidates:
            level = _absorb_level(hit)
            if level:
                return _register(hit, level)
        try:
            add_result = await self._write_memory(
                messages=[{"role": "user", "content": text}],
                user_id=self._uid,
                infer=False,
                metadata={
                    "type": "rule",
                    "polarity": polarity,
                    "topic": rule["topic"],
                    "refs": refs,
                    "fingerprint": fp,
                    "prompt_version": prompt_version,
                    "source": source,
                },
            )
            created = add_result.get("results", [])
        except Exception as e:
            logger.warning("Rule add error (possibly already exists), attempting search backfill: %s", repr(e)[:200])
            try:
                for hit in await _search_candidates():
                    level = _absorb_level(hit)
                    if level:
                        return _register(hit, level)
                out["skipped"].append({"fingerprint": fp, "reason": f"rule add error + search no results: {e}"})
                return False
            except Exception as e2:
                out["skipped"].append(
                    {"fingerprint": fp, "reason": f"rule write failed (add+search dual error): {e}/{e2}"}
                )
                return False
        if not created:
            out["skipped"].append({"fingerprint": fp, "reason": "rule write failed"})
            return False
        await self._tag_new_cards([{"id": c["id"], "memory": c.get("memory", text)} for c in created if c.get("id")])
        rules_state[fp] = self._slim_rule_entry(created[0]["id"], member_ids, prompt_version, polarity)
        self._touched_rules.add(fp)
        return True

    async def _generalize_one(
        self, out: dict, rules_state: dict, cluster_eps: list, polarity: str, member_ids: list, fp: str
    ) -> None:
        """Single-rule generalization: LLM generalizes one rule, calls _write_rule_persistently to write"""
        prompt = build_generalize_prompt(cluster_eps, polarity)
        rule, err = None, None
        for _attempt in (1, 2):
            try:
                output = await asyncio.to_thread(self._call_llm, prompt)
            except BudgetExceeded:
                raise
            except Exception as e:
                err = f"LLM call failed: {e}"
                break
            rule, err = parse_generalization(output, member_ids)
            if err is None:
                break
        if err:
            out["skipped"].append({"fingerprint": fp, "reason": err})
            return
        if rule is None:
            out["skipped"].append({"fingerprint": fp, "reason": "no invariant to generalize (empty array from LLM)"})
            return
        text = compose_rule_text(rule, polarity)
        ok = await self._write_rule_persistently(text, polarity, rule, member_ids, fp, out, rules_state)
        if ok:
            out["generalized"] += 1
            await self._write_audit(
                {
                    "pass": "rule",
                    "fingerprint": fp,
                    "polarity": polarity,
                    "topic": rule["topic"],
                    "members": len(member_ids),
                    "ts": time.time(),
                }
            )

    async def _generalize_multi(
        self,
        out: dict,
        rules_state: dict,
        cluster_eps: list,
        polarity: str,
        member_ids: list,
        cluster_fp: str,
        min_cluster: int,
    ) -> None:
        """Single-cluster rule generalization: n>1 LLM autonomously splits by topic into multiple, n=1 uses single-rule prompt adapter"""
        if self._rules_cfg.get("max_rules_per_cluster", 1) > 1:
            prompt = build_multi_generalize_prompt(cluster_eps, polarity)

            def parse_fn(output):
                return parse_multi_generalization(output, member_ids, min_cluster)

            tag = "multi-rule"
        else:
            prompt = build_generalize_prompt(cluster_eps, polarity)

            def parse_fn(output):
                return _make_single_rule_list(parse_generalization(output, member_ids), member_ids)

            tag = "single-rule"
        rules, err = None, None
        for _attempt in (1, 2):
            try:
                output = await asyncio.to_thread(self._call_llm, prompt)
            except BudgetExceeded:
                raise
            except Exception as e:
                err = f"LLM call failed: {e}"
                break
            rules, err = parse_fn(output)
            if err is None:
                break
        if err:
            out["skipped"].append({"fingerprint": cluster_fp, "reason": f"{tag}: {err}"})
            return
        if rules is None:
            out["skipped"].append(
                {"fingerprint": cluster_fp, "reason": f"{tag}: no invariant to generalize (empty array from LLM)"}
            )
            return
        for rule in rules:
            multi_fp = multi_rule_fingerprint(cluster_fp, rule["topic"])
            text = compose_rule_text(rule, polarity)
            ok = await self._write_rule_persistently(text, polarity, rule, member_ids, multi_fp, out, rules_state)
            if ok:
                out["generalized"] += 1
                await self._write_audit(
                    {
                        "pass": "rule",
                        "fingerprint": multi_fp,
                        "polarity": polarity,
                        "topic": rule["topic"],
                        "members": len(rule.get("refs", member_ids)),
                        "ts": time.time(),
                    }
                )

    # ------------------------------------------------------------------
    # Directive mode pass (p7-s3): auto_capture memory clustering -> dedicated DIRECTIVE_PROMPT -> rule ingest
    # ------------------------------------------------------------------

    @staticmethod
    def _directive_fp_known(rules_state: dict, fp: str) -> bool:
        """Is raw cluster fingerprint known (top-level key or alias_fps of existing entry)

        D2: write path only stores multi_fp (multi_rule_fingerprint(fp, topic)); if only checking
        top-level keys, raw-fp idempotent check never hits (dead code); alias_fps and top-level
        keys co-origin check becomes effective afterward.
        """
        if fp in rules_state:
            return True
        return any(fp in (v.get("alias_fps") or []) for v in rules_state.values())

    @staticmethod
    def _record_fp_alias(entry: dict, fp: str, cap: int = 50) -> None:
        """Store raw cluster fingerprint to existing rule entry alias_fps (truncate to prevent bloat; truncation only wastes one extra LLM call, self-healing)"""
        alias = entry.setdefault("alias_fps", [])
        if fp not in alias:
            alias.append(fp)
            entry["alias_fps"] = alias[-cap:]

    async def _fetch_rule_payload(self, rule_id: str) -> dict | None:
        """Slim state (2a, 2026-12-04): re-fetch a rule's text/topic/refs from mem0 by rule_id.

        rules_state entries no longer persist text/topic/refs (per-entry ~2KB text +
        ~1KB refs duplication removed); the generational rewrite path is the only consumer
        and re-fetches on demand (precedent: gc's mem0 get probe). Fail-closed: returns None
        on miss or error so the caller skips the merge instead of writing from stale data.
        """
        try:
            mem = await asyncio.to_thread(self._service._memory.get, rule_id)
        except Exception as e:
            logger.warning("rule payload re-fetch failed for %s: %s", (rule_id or "")[:8], repr(e)[:120])
            return None
        if not mem:
            return None
        md = mem.get("metadata") or {}
        return {"text": mem.get("memory") or "", "topic": md.get("topic") or "", "refs": md.get("refs") or []}

    @classmethod
    def _slim_rule_entry(cls, rule_id: str, member_ids: list, prompt_version: str, polarity: str) -> dict:
        """Slim state (2c) entry shape: {rule_id, member_hashes, prompt_version, polarity,
        created_at}. Member ids are stored as sorted 8-byte SHA-256 prefixes; status/
        superseded_by/alias_fps are added lazily by the flows that need them."""
        return {
            "rule_id": rule_id,
            "member_hashes": cls._member_hashes(member_ids),
            "prompt_version": prompt_version,
            "polarity": polarity,
            "created_at": time.time(),
        }

    @staticmethod
    def _format_directives(directives: list[dict]) -> str:
        lines = []
        for i, d in enumerate(directives, 1):
            lines.append(f"{i}. {d['memory']}")
        return "\n".join(lines)

    async def _directives_pass(self, state: dict, memories=None) -> dict:
        current_scope.set("directives")  # usage attribution
        if not self._rules_cfg.get("enabled"):
            return {"ran": False, "reason": "directive mode disabled (rules.enabled=false)"}

        # Caller (consolidate_batch gate) passes the already-fetched pool when the
        # counter gate passes; direct callers (tests) default to a fresh fetch
        all_mem = memories if memories is not None else await self._service.get_all_memories(self._uid)
        directives: dict[str, dict] = {}
        for m in all_mem.results:
            meta = m.metadata or {}
            if meta.get("type") == "auto_capture":
                directives[m.id] = {
                    "id": m.id,
                    "memory": m.memory,
                    "session_id": meta.get("session_id", ""),
                    "scene": meta.get("scene", ""),
                }

        min_cluster = self._rules_cfg.get("min_cluster", 3)
        if len(directives) < min_cluster:
            return {"ran": False, "reason": f"insufficient directive memories ({len(directives)}<{min_cluster})"}

        session_ids = {d["session_id"] for d in directives.values()}
        if len(session_ids) < 2:
            return {
                "ran": False,
                "reason": f"directives from single session only ({len(session_ids)}, need >=2 different sessions)",
            }

        if not await self._try_lock("__rules__"):
            return {"ran": False, "reason": "another device is generalizing rules"}
        try:
            top_k = self._rules_cfg.get("top_k", 7)
            neighbor_mode = self._rules_cfg.get("neighbor_mode", "keyword")
            search_mode = "keyword" if neighbor_mode == "keyword" else None
            bm25_k = self._rules_cfg.get("bm25_k", 1.5)
            scene_gate = self._rules_cfg.get("scene_gate", False)

            neighbor_map: dict[str, list] = {}
            for eid, d in directives.items():
                res = await self._service.search_memory(
                    d["memory"],
                    self._uid,
                    top_k=top_k,
                    filters={"AND": [{"type": "auto_capture"}]},
                    search_mode=search_mode,
                    bm25_k=bm25_k,
                )
                neighbor_map[eid] = [(r.id, r.score or 0.0) for r in res.results if r.id != eid]

            cluster_input = [{"id": d["id"], "text": d["memory"], "scene": d["scene"]} for d in directives.values()]
            clusters = build_clusters(
                cluster_input,
                lambda eid: neighbor_map.get(eid, []),
                self._rules_cfg.get("similarity", 0.75),
                min_cluster,
                scene_gate=scene_gate,
                anchor_df_ratio=self._rules_cfg.get("anchor_df_ratio", 0.05),
            )

            valid_clusters = []
            for member_ids in clusters:
                cluster_sessions = {directives[mid]["session_id"] for mid in member_ids if mid in directives}
                if len(cluster_sessions) >= 2:
                    valid_clusters.append(member_ids)

            if not valid_clusters:
                return {"ran": True, "clusters": 0, "generalized": 0, "reason": "all clusters from single session only"}

            await self._ensure_rules_loaded(state)
            rules_state = state.setdefault("rules", {})
            out = {
                "ran": True,
                "directives_total": len(directives),
                "clusters": len(valid_clusters),
                "generalized": 0,
                "skipped": [],
            }

            # Window rotation (fairness fix): build_clusters sorts desc by size (rule.py), naive top
            # max_per_window = always process only the largest clusters——small clusters permanently starve
            # (production evidence: o3 pure cluster ranked 3rd for 5+ consecutive rounds zero regeneration,
            # 62-member megacluster occupies slot 1 every round). Cursor ring slicing ensures each cluster
            # is evaluated at least once every ceil(n/w) rounds; skipped clusters still consume slots
            # (they were already evaluated), cursor stores only a scalar (table by cluster fp would
            # create garbage keys on drift).
            max_window = self._rules_cfg.get("max_per_window", 2)
            n_clusters = len(valid_clusters)
            cursor = int(state.get("directive_window_cursor") or 0) % n_clusters
            ordered = valid_clusters[cursor:] + valid_clusters[:cursor]
            state["directive_window_cursor"] = (cursor + max_window) % n_clusters

            for member_ids in ordered[:max_window]:
                cluster_dir_ids = [mid for mid in member_ids if mid in directives]
                cluster_dirs = [directives[mid] for mid in cluster_dir_ids]
                if len(cluster_dirs) < min_cluster:
                    continue

                fp = cluster_fingerprint(member_ids)
                if self._directive_fp_known(rules_state, fp):
                    out["skipped"].append({"fingerprint": fp, "reason": "fingerprint hit (directive idempotent skip)"})
                    continue

                # D3: existing directive rule member overlap absorption (mirrors rules pass donor-merge :576-585).
                # Cluster members drift with new captures -> cluster fingerprint/topic naming drift -> triple
                # idempotent failure, synonymous rules
                # regenerate hourly (production evidence: o3 topic has 6 dr1 entries, mem0 synonymous rules >= 3).
                # Overlap hit reuses existing entry: member_ids union + raw fp stored as alias_fps,
                # no LLM cost, no new memory; only absorb dr1 and non-superseded (rl1 semantics different,
                # rules pass has its own donor logic). Threshold max(3, 60%): 43-member cluster drift
                # of 1-2 members always hits; 5-member new topic cluster sharing 2 members not falsely absorbed.
                absorb_key, absorb_overlap = None, 0
                member_hashes = set(self._member_hashes(member_ids))
                for k, v in rules_state.items():
                    if v.get("prompt_version") != DIRECTIVE_PROMPT_VERSION or v.get("status") == "superseded":
                        continue
                    overlap = len(member_hashes & self._entry_member_set(v))
                    if overlap > absorb_overlap:
                        absorb_key, absorb_overlap = k, overlap
                if absorb_key and absorb_overlap >= max(3, int(len(member_ids) * 0.6)):
                    entry = rules_state[absorb_key]
                    entry["member_hashes"] = sorted(self._entry_member_set(entry) | member_hashes)
                    self._record_fp_alias(entry, fp)
                    self._touched_rules.add(absorb_key)
                    out["skipped"].append(
                        {
                            "fingerprint": fp,
                            "reason": (
                                f"existing directive rule absorbed (overlap {absorb_overlap}/{len(member_ids)}, reuse {absorb_key[:8]})"
                            ),
                        }
                    )
                    continue

                prompt = DIRECTIVE_PROMPT.format(
                    count=len(cluster_dirs),
                    directives=self._format_directives(cluster_dirs),
                )

                rules, err = None, None
                for _attempt in (1, 2):
                    try:
                        output = await asyncio.to_thread(self._call_llm, prompt)
                    except BudgetExceeded:
                        raise
                    except Exception as e:
                        err = f"LLM call failed: {e}"
                        break
                    rules, err = parse_multi_generalization(output, cluster_dir_ids, min_cluster)
                    if err is None:
                        break
                if err:
                    out["skipped"].append({"fingerprint": fp, "reason": f"directive mode: {err}"})
                    continue

                first_ok_fp = None
                for rule in rules:
                    multi_fp = multi_rule_fingerprint(fp, rule["topic"])
                    text = compose_rule_text(rule, POLARITY_POSITIVE)
                    ok = await self._write_rule_persistently(
                        text,
                        POLARITY_POSITIVE,
                        rule,
                        member_ids,
                        multi_fp,
                        out,
                        rules_state,
                        source="consolidation-directive",
                        prompt_version=DIRECTIVE_PROMPT_VERSION,
                    )
                    if ok:
                        out["generalized"] += 1
                        first_ok_fp = first_ok_fp or multi_fp
                        await self._write_audit(
                            {
                                "pass": "directive",
                                "fingerprint": multi_fp,
                                "polarity": POLARITY_POSITIVE,
                                "topic": rule["topic"],
                                "members": len(rule.get("refs", member_ids)),
                                "ts": time.time(),
                            }
                        )
                # D2: raw cluster fingerprint stored to first written entry——subsequent rounds with same members hit
                # idempotently
                # (previously only stored multi_fp, :920 raw-fp check never hit = dead code)
                if first_ok_fp and first_ok_fp in rules_state:
                    self._record_fp_alias(rules_state[first_ok_fp], fp)
                    self._touched_rules.add(first_ok_fp)

            if out["generalized"]:
                state.setdefault("totals", {"runs": 0, "episodes": 0})
                state["totals"]["rules"] = len(rules_state)
            return out
        finally:
            await self._unlock("__rules__")

    # ------------------------------------------------------------------
    # Task checkpoint (p7-s2): interrupted session -> resume card
    # ------------------------------------------------------------------

    async def _read_todo(self, sid: str) -> list | None:
        try:
            async with self._storage.open(f"sessions/{self._uid}/{sid}/todo.json") as f:
                return json.loads(f.read().decode("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    async def _session_task_memory(self, sid: str) -> str | None:
        """Memory id of existing task card for this session (None if none)"""
        all_mem = await self._service.get_all_memories(self._uid)
        for m in all_mem.results:
            meta = m.metadata or {}
            if meta.get("type") == "task" and meta.get("session_id") == sid:
                return m.id
        return None

    async def _tasks_pass(self, state: dict) -> dict:
        """Task checkpoint pass: interrupted sessions -> task card extraction; completed sessions -> task card deletion

        All deterministic gates: incomplete todos (zero LLM), interruption check (updated exceeds idle_seconds),
        todo fingerprint idempotent, completion-state deletion; LLM only does 1 checkpoint extraction per session.
        """
        current_scope.set("tasks")  # usage attribution
        if not self._tasks_cfg.get("enabled"):
            return {"ran": False, "reason": "task checkpoint disabled"}
        try:
            async with self._storage.open("sync/cursor.json") as f:
                cursor = json.loads(f.read().decode("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {"ran": False, "reason": "no synced sessions"}

        tasks_state = state.setdefault("tasks", {})
        out = {"ran": True, "snapshotted": 0, "completed": 0, "skipped": []}
        processed = 0
        for sid, cur in sorted(cursor.items()):
            if processed >= self._tasks_cfg["max_per_window"]:
                break
            # Per-session fingerprint pre-check (F2, 2026-12-03): skip the distributed
            # lock + todo fetch when this exact cursor state was already evaluated and
            # produced no in_progress card. The lock cycle is ~570 consolidation-scope S3
            # ops/round on a 190-session cursor (put_if_absent + unlock read + delete)
            # -- measured 73K put/del pairs/day -- while todo.json exists for only ~5%
            # of sessions, so nearly all lock churn was pure idle waste. cursor_updated
            # is recorded only on time-invariant outcomes (no todo / completion handled /
            # snapshot produced); a cursor bump invalidates the fingerprint and triggers
            # re-evaluation. An in_progress card never skips (completion cleanup must not
            # regress). Note: a todo re-opening without a cursor bump is invisible here,
            # but sync only re-uploads todo.json inside the cursor.updated<session.updated
            # branch, so the fingerprint and sync gate see the same staleness (verified
            # 2026-12-03) -- F2 does not amplify that pre-existing risk.
            rec0 = tasks_state.get(sid) or {}
            cur_updated = cur.get("updated", 0)
            if cur_updated and rec0.get("cursor_updated") == cur_updated and rec0.get("status") != "in_progress":
                out["skipped"].append({"session_id": sid, "reason": "unchanged since last check"})
                continue
            # Session-level distributed lock (F7/#18): same as episodes pass; do not wait on miss,
            # Prevent multiple devices from concurrently producing cards for the same interrupted session
            if not await self._try_lock(sid):
                out["skipped"].append({"session_id": sid, "reason": "another device processing (locked)"})
                continue
            try:
                if await self._task_session_step(sid, cur, tasks_state, out):
                    processed += 1
            finally:
                await self._unlock(sid)
        if out["snapshotted"] or out["completed"]:
            state.setdefault("totals", {})["tasks_active"] = sum(
                1 for v in tasks_state.values() if v.get("status") == "in_progress"
            )
        # #22: round-level summary log——normal skip (active/locked) clustered by reason + cursor size,
        # cover "zero output unattributable" scenario (session count shrinkage visible when scene covered by sync)
        if cursor:
            reasons = Counter(s["reason"] for s in out["skipped"])
            logger.info(
                "tasks pass round: cursor=%d snapshotted=%d completed=%d skipped=%d%s",
                len(cursor),
                out["snapshotted"],
                out["completed"],
                len(out["skipped"]),
                f" reasons={dict(reasons)}" if reasons else "",
            )
        return out

    def _task_card_id(self, sid: str) -> str:
        """Task card deterministic ID (F7/#20b): same user same session constant——retries/replays/dual-writes
        converge to single row; gc/audit can reconstruct reference by formula; state.task_id dangling eliminated
        structurally."""
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"agentstore:task:{self._uid}:{sid}"))

    async def _task_session_step(self, sid: str, cur: dict, tasks_state: dict, out: dict) -> bool:
        """Process task checkpoint for single session (caller already holds session lock). Returns True=card produced (counted toward window quota)."""
        from .task import (
            TASK_PROMPT_VERSION,
            build_task_prompt,
            compose_task_text,
            parse_task,
            pending_todos,
            transcript_tail,
        )

        todo_data = await self._read_todo(sid)
        if todo_data is None:
            logger.debug("tasks pass skip %s: no todo.json (old session)", sid)
            # F2 fingerprint: time-invariant outcome (todo.json absent); preserve any
            # existing record fields. status="no_todo" is a plain marker -- tasks_active
            # and gc only count/clean in_progress, so the marker does not disturb either.
            rec_nt = dict(tasks_state.get(sid) or {})
            rec_nt.update({"status": "no_todo", "cursor_updated": cur.get("updated", 0), "updated_at": time.time()})
            tasks_state[sid] = rec_nt
            self._touched_tasks.add(sid)
            return False  # Old session without todo.json (synced before sync extension), skip
        pending = pending_todos(todo_data)
        existing_task_id = await self._session_task_memory(sid)

        if not pending:
            # Completion state: all todos green -> delete task card. Delete target = scanned hits U state records U
            # deterministic ID derivation (union dedup of three; delete idempotent, no-op if not exists), ensures scan
            # truncation /
            # state drift / new-old ID co-existence all converge.
            rec = tasks_state.get(sid) or {}
            targets = {self._task_card_id(sid), existing_task_id, rec.get("task_id")} - {None}
            had_card = bool(existing_task_id or rec.get("status") == "in_progress")
            for tid in targets:
                await self._service.delete_memory(tid)
            if had_card and targets:
                out["completed"] += 1
                await self._write_audit({"pass": "task", "session_id": sid, "action": "completed", "ts": time.time()})
            if sid in tasks_state:
                # State marks done (not delete——CAS merge is union semantics, key deletion does not propagate; status
                # marking does)
                tasks_state[sid]["status"] = "done"
                tasks_state[sid]["updated_at"] = time.time()
                self._touched_tasks.add(sid)
            else:
                # No prior record (card never created): still persist the fingerprint so
                # the per-session pre-check skips this green-but-cardless session next
                # round (F2)
                tasks_state[sid] = {
                    "status": "done",
                    "cursor_updated": cur.get("updated", 0),
                    "updated_at": time.time(),
                }
                self._touched_tasks.add(sid)
            # F2 fingerprint: recorded only after the delete loop completed (failures
            # propagate before this point and leave no marker -> retried next round)
            tasks_state[sid]["cursor_updated"] = cur.get("updated", 0)
            return False

        # Interruption check: snapshot only if session stale beyond threshold (don't bother active sessions)
        updated_ms = cur.get("updated", 0)
        updated_s = updated_ms / 1000.0 if updated_ms > 1e12 else float(updated_ms)
        if time.time() - updated_s < self._tasks_cfg["idle_seconds"]:
            out["skipped"].append({"session_id": sid, "reason": "session still active"})
            return False

        # Idempotent: todo content unchanged and task card exists -> skip
        todo_hash = hashlib.sha1("\n".join(pending).encode("utf-8")).hexdigest()[:16]
        rec = tasks_state.get(sid) or {}
        if rec.get("todo_hash") == todo_hash and rec.get("prompt_version") == TASK_PROMPT_VERSION and existing_task_id:
            logger.debug("tasks pass skip %s: idempotent hit (todo unchanged and task card exists)", sid)
            return False

        export_data = await self._read_export(sid)
        if not export_data:
            logger.debug("tasks pass skip %s: no export.json", sid)
            return False
        info = export_data.get("info", {})
        scene = info.get("directory") or "unknown project"
        occurred_ms = (info.get("time") or {}).get("updated") or updated_ms
        occurred_at = occurred_ms / 1000.0 if occurred_ms > 1e12 else float(occurred_ms or time.time())
        date = datetime.fromtimestamp(occurred_at, tz=UTC).strftime("%Y-%m-%d")
        export_s3_path = (
            f"s3://{self._storage._bucket}/sessions/{self._uid}/{sid}/export.json"
            if hasattr(self._storage, "_bucket")
            else f"sessions/{self._uid}/{sid}/export.json"
        )

        task, err = None, None
        prompt = build_task_prompt(pending, transcript_tail(export_data))
        for _attempt in (1, 2):
            try:
                output = await asyncio.to_thread(self._call_llm, prompt)
            except BudgetExceeded:
                raise
            except Exception as e:
                err = f"LLM call failed: {e}"
                break
            task, err = parse_task(output)
            if err is None:
                break
        if err:
            out["skipped"].append({"session_id": sid, "reason": err})
            # #22: error skip logged to audit——LLM single-point failure originally left zero persistent trace (T8
            # unattributable suspect)
            await self._write_audit(
                {"pass": "task", "session_id": sid, "action": "skipped", "reason": err, "ts": time.time()}
            )
            return False

        # Generational write (F7/#20b): deterministic ID + idempotent upsert——retries/dual-device replays converge to
        # single row;
        # old random ID legacy cards (produced before this fix) cleaned up after successful upsert (write first then
        # delete,
        # prevent permanent loss window where old card already deleted before upsert fails, R1)
        card_id = self._task_card_id(sid)
        try:
            await self._service.upsert_managed_card(
                user_id=self._uid,
                card_id=card_id,
                text=compose_task_text(task, pending, scene, date),
                metadata={
                    "type": "task",
                    "status": "in_progress",
                    "session_id": sid,
                    "goal": task["goal"],
                    "current_step": task["current_step"],
                    "blocker": task.get("blocker", ""),
                    "pending": pending[:10],
                    "scene": scene,
                    "occurred_at": occurred_at,
                    "refs": [export_s3_path],
                    "prompt_version": TASK_PROMPT_VERSION,
                    "source": "consolidation-task",
                },
            )
            if existing_task_id and existing_task_id != card_id:
                await self._service.delete_memory(existing_task_id)
        except Exception as e:
            err = f"task card write failed: {e}"
            out["skipped"].append({"session_id": sid, "reason": err})
            # #22: error skip logged to audit (same protocol as LLM failure)
            await self._write_audit(
                {"pass": "task", "session_id": sid, "action": "skipped", "reason": err, "ts": time.time()}
            )
            return False
        tasks_state[sid] = {
            "todo_hash": todo_hash,
            "task_id": card_id,
            "status": "in_progress",
            "prompt_version": TASK_PROMPT_VERSION,
            "updated_at": time.time(),
            # F2 fingerprint: snapshot is a time-invariant outcome for this cursor state;
            # in_progress status keeps the pre-check skip disabled (completion cleanup
            # must keep re-evaluating)
            "cursor_updated": cur.get("updated", 0),
        }
        self._touched_tasks.add(sid)
        out["snapshotted"] += 1
        await self._write_audit(
            {
                "pass": "task",
                "session_id": sid,
                "action": "snapshot",
                "goal": task["goal"],
                "pending": len(pending),
                "ts": time.time(),
            }
        )
        return True

    # ------------------------------------------------------------------
    # Batch processing & main loop
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Profile layer (phase 2, pland #34): per-entity persona pages
    # ------------------------------------------------------------------

    async def _speaker_roster(self, state: dict) -> dict:
        """Candidate entity names from recall-track 'Name:' message prefixes.

        Cached in state under "profile_roster" keyed by the recall file-set fingerprint —
        rescans only when the recall layout changes (reading every messages.json each round
        would be wasteful; the fingerprint makes rescans event-driven).
        """
        import hashlib

        files = await self._storage.list_files(f"recall/{self._uid}", recursive=True)
        sids = set()
        for f in files:
            parts = f.split("/")
            # Backend path semantics differ (S3: relative to prefix; Local: relative to root) —
            # parse from the tail, same as list_sessions.
            if len(parts) >= 2 and parts[-1] == "messages.json":
                sids.add(parts[-2])
        files_fp = hashlib.md5("|".join(sorted(sids)).encode()).hexdigest()
        cached = state.get("profile_roster") or {}
        if cached.get("files_fp") == files_fp:
            return cached.get("counts", {})
        counts: dict[str, int] = {}
        for sid in sorted(sids):
            try:
                async with self._storage.open(f"recall/{self._uid}/{sid}/messages.json") as f:
                    data = json.loads(f.read().decode("utf-8"))
            except Exception:
                continue  # Corrupt/missing session recall never blocks the roster
            for name, n in extract_speaker_counts(data.get("messages", [])).items():
                counts[name] = counts.get(name, 0) + n
        state["profile_roster"] = {"files_fp": files_fp, "counts": counts}
        return counts

    async def _profiles_pass(self, state: dict) -> dict:
        """Profile generation pass: aggregate fact memories per (app_id, speaker name),
        distill one persona page per entity via LLM, store as type=profile|candidate.

        - Dirty detection: fingerprint over the entity's supporting memory ids; unchanged
          fingerprint skips regeneration (no LLM burned).
        - Replacement is fail-closed (lesson from pland #16): if deleting the old page
          fails, the new page is NOT added (retry next round) — never two live pages.
        - Budget: one LLM call per dirty entity, capped by max_entities_per_round;
          BudgetExceeded propagates to abort the round gracefully.
        """
        current_scope.set("profiles")  # usage attribution
        if not self._profiles_cfg.get("enabled"):
            return {"ran": False, "reason": "profile generation disabled"}
        if not await self._try_lock("__profiles__"):
            return {"ran": False, "reason": "another device is generating profiles"}
        out: dict = {"ran": True, "generated": 0, "candidates": 0, "refreshed": 0, "skipped": 0, "failed": 0}
        try:
            all_mem = await self._service.get_all_memories(self._uid)
            facts_by_scope: dict[str, list[dict]] = {}
            for m in all_mem.results:
                meta = m.metadata or {}
                if (meta.get("type") or "memory") != "memory":
                    continue  # Facts only — never aggregate episodes/rules/profiles themselves
                scope = meta.get("app_id") or "default"
                facts_by_scope.setdefault(scope, []).append(
                    {"id": m.id, "memory": m.memory, "created_at": getattr(m, "created_at", None)}
                )
            if not facts_by_scope:
                return {**out, "reason": "no fact memories"}
            roster = await self._speaker_roster(state)
            if not roster:
                return {**out, "reason": "no named speakers in recall track"}

            min_mentions = self._profiles_cfg.get("min_mentions", 3)
            min_evidence = self._profiles_cfg.get("min_evidence", 2)
            max_memories = self._profiles_cfg.get("max_memories", 50)
            max_entities = self._profiles_cfg.get("max_entities_per_round", 10)

            candidates: list[tuple[str, str, list[dict]]] = []
            for scope, mems in facts_by_scope.items():
                for name in roster:
                    mentions = entity_mentions(mems, name)
                    if len(mentions) >= min_mentions:
                        candidates.append((scope, name, mentions))
            # Largest evidence base first; deterministic tiebreak for reproducibility
            candidates.sort(key=lambda c: (-len(c[2]), c[0], c[1]))

            profiles_state = state.setdefault("profiles", {})
            for scope, name, mentions in candidates[:max_entities]:
                entity_key = normalize_entity_key(name)
                key = f"{scope}|{entity_key}"
                fp = profile_fingerprint([m["id"] for m in mentions])
                entry = profiles_state.get(key) or {}
                if entry.get("fingerprint") == fp and entry.get("memory_id"):
                    out["skipped"] += 1
                    continue
                mentions_sorted = sorted(mentions, key=lambda m: str(m.get("created_at") or ""), reverse=True)
                texts = [m["memory"][:400] for m in mentions_sorted[:max_memories]]
                try:
                    raw = await asyncio.to_thread(self._call_llm, build_profile_prompt(name, texts))
                    parsed = parse_profile_output(raw)
                except BudgetExceeded:
                    raise  # Round-level abort handled by _batch_locked
                except Exception as e:
                    out["failed"] += 1
                    logger.warning(f"profile generation failed for {key}: {e}")
                    continue
                if not parsed or not parsed["traits"]:
                    out["failed"] += 1
                    # Persist the fingerprint so an unchanged evidence set is not retried forever
                    profiles_state[key] = {**entry, "fingerprint": fp, "status": "empty", "updated": time.time()}
                    self._touched_profiles.add(key)
                    continue
                status = classify_profile(parsed, min_evidence)
                text = render_profile_text(name, parsed)
                version = int(entry.get("version", 0)) + 1
                # Fail-closed replacement: old page must be gone before the new one lands
                if entry.get("memory_id"):
                    try:
                        await self._service.delete_memory(entry["memory_id"])
                    except Exception as e:
                        out["failed"] += 1
                        logger.warning(f"profile replace aborted for {key}: old page delete failed: {e}")
                        continue
                add_result = await self._write_memory(
                    messages=[{"role": "user", "content": text}],
                    user_id=self._uid,
                    infer=False,
                    metadata={
                        "type": status,
                        "entity_key": entity_key,
                        "entity_name": name,
                        "app_id": scope,  # same field as fact memories — one filter covers both
                        "refs": [m["id"] for m in mentions_sorted[:max_memories]],
                        "source": "consolidation-profiles",
                        "prompt_version": PROFILE_PROMPT_VERSION,
                        "profile_version": version,
                    },
                )
                results = add_result.get("results", [])
                if not results:
                    out["failed"] += 1
                    continue
                profiles_state[key] = {
                    "fingerprint": fp,
                    "memory_id": results[0]["id"],
                    "version": version,
                    "status": status,
                    "entity_name": name,
                    "app_id": scope,
                    "updated": time.time(),
                }
                self._touched_profiles.add(key)
                if entry.get("memory_id"):
                    out["refreshed"] += 1
                elif status == "candidate":
                    out["candidates"] += 1
                else:
                    out["generated"] += 1
            return out
        finally:
            await self._unlock("__profiles__")

    def _new_progress(self, trigger: str) -> dict:
        return {
            "trigger": trigger,  # manual (consolidate trigger) | auto (idle loop)
            "phase": "starting",  # starting → episodes → rules → tasks
            "session_id": None,
            "processed": 0,
            "total": 0,
            "started_at": time.time(),
        }

    async def trigger(self) -> dict:
        """Async trigger one consolidation round (manual): immediate return, server runs in background.

        If already running (manual round or idle round), reject and return current progress.
        """
        if self._progress is not None or self._run_lock.locked():
            return {"started": False, "reason": "consolidation in progress", "progress": dict(self._progress or {})}
        self._progress = self._new_progress("manual")
        # Must hold task reference: event loop uses only weak references; GC may collect long tasks causing silent
        # mid-run cancellation
        self._bg_task = asyncio.create_task(self._batch_tracked(force=True))
        out = {"started": True}
        if self._usage and self._usage.s3_exceeded():
            out["s3_budget_exceeded"] = True
        return out

    async def _batch_tracked(self, force: bool):
        try:
            await self.consolidate_batch(force=force, trigger="manual")
        except Exception as e:
            logger.warning(f"Manual trigger consolidation round exception: {e}")
        finally:
            self._progress = None

    def _track(self, **kw):
        """In-batch progress reporting (best-effort; in-process memory only)"""
        if self._progress is not None:
            self._progress.update(kw)

    async def consolidate_batch(self, force: bool = False, trigger: str = "auto") -> dict:
        """Consolidate a batch of pending sessions (force=True skips idle check, for manual trigger)

        Two-level concurrency protection: in-process asyncio.Lock (manual trigger vs idle loop cannot collide) +
        session-level S3 distributed lock (multi-device won't duplicate-consolidate the same session; skip to next on lock
        failure).

        progress ownership: if no in-progress progress after acquiring lock (e.g. retry direct call path), create and own
        cleanup;
        if outer layer pre-set (trigger()/idle loop pre-reserve to prevent races), reuse and let outer layer clean up.
        """
        async with self._run_lock:
            owns_progress = self._progress is None
            if owns_progress:
                self._progress = self._new_progress(trigger)
            token = current_s3_scope.set("consolidation")
            try:
                return await self._batch_locked(force)
            finally:
                current_s3_scope.reset(token)
                if owns_progress:
                    self._progress = None

    async def _batch_locked(self, force: bool) -> dict:
        """consolidate_batch inner-lock body (progress already prepared by caller)"""
        # S3 soft quota check before any state read: automatic rounds pause; manual
        # (force=True) bypasses it. Keeps a paused loop from spending S3 on state loads.
        if not force and self._usage and self._usage.s3_exceeded():
            logger.warning("consolidation round skipped: daily S3 budget exceeded")
            return {"ran": False, "reason": "s3_budget_exceeded", "s3_budget_exceeded": True}
        state = await self._load_state()
        if not force:
            idle_for = time.time() - await self._last_activity_ts()
            if idle_for < self._idle_seconds:
                return {
                    "ran": False,
                    "reason": f"idle threshold not met (need {int(self._idle_seconds - idle_for)}s more)",
                }
        # Daily token budget: whole round skipped gracefully when exceeded — sessions stay
        # pending (no retry burn), next round retries automatically after UTC midnight.
        if self._usage and self._usage.exceeded():
            logger.warning("consolidation round skipped: daily token budget exceeded")
            return {"ran": False, "reason": "budget_exceeded", "budget_exceeded": True}
        pending = await self._pending_sessions(state)
        results = []
        locked_skip = 0
        processed = 0
        rules_out: dict = {}
        directives_out: dict = {}
        tasks_out: dict = {}
        profiles_out: dict = {}
        budget_aborted = False
        s3_aborted = False
        # True when episode counter state (buckets / recount stamp / rules baseline) was
        # mutated this round and must reach state.json even if no pass produced output
        ep_counter_changed = False
        ac_counter_changed = False
        try:
            episodes_enabled = self._episodes_cfg.get("enabled", True)
            if episodes_enabled:
                self._track(phase="episodes", total=min(len(pending), self._batch_size))
            for i, (sid, updated) in enumerate(pending if episodes_enabled else []):
                if processed >= self._batch_size:
                    break
                if not force and self._usage:
                    self._usage.s3_guard()
                if not await self._try_lock(sid):
                    locked_skip += 1
                    continue  # Another device is consolidating -> skip to next (no dead wait)
                self._track(session_id=sid)
                try:
                    audit = await self._consolidate_one(sid, updated, state)
                finally:
                    await self._unlock(sid)
                results.append(audit)
                await self._write_audit(audit)
                processed += 1
                self._track(processed=processed)
                if processed < self._batch_size:
                    await asyncio.sleep(self._delay)
            if processed:
                state.setdefault("totals", {"runs": 0, "episodes": 0})
                state["totals"]["runs"] += 1
                state["totals"]["episodes"] += sum(r.get("episodes", 0) for r in results)
                state["last_run"] = time.time()
                if self._progress is not None:
                    state["last_trigger"] = self._progress.get("trigger")
                # Episode counter: fold created episodes into our bucket. Replace-flow
                # deletions of old episodes arrive via the MemoryService hook (pending
                # delta), not here -- single subtraction source avoids double counting.
                # Buckets not yet initialized -> skip; the gate recount then initializes
                # from the live count, which already includes these episodes.
                created_eps = sum(r.get("episodes", 0) for r in results)
                ep_buckets = state.get("ep_count_by_device")
                if ep_buckets is not None and created_eps:
                    ep_buckets[self._device_id] = ep_buckets.get(self._device_id, 0) + created_eps
                    ep_counter_changed = True
            if not force and self._usage:
                self._usage.s3_guard()
            # Rules generalization pass (p6-s3 (v2)): runs alongside after episode phase; self-fingerprint idempotent.
            # Incremental gate: only runs when episode count has grown by >= min_cluster since last rules pass.
            # Episode counter gate (2026-12-01): the per-round full-pool scan that fed this gate
            # (~9MB vector+payload pull every idle cycle, ~140 wasted scans/day) is replaced by a
            # maintained per-device counter in state["ep_count_by_device"]: the episodes phase adds
            # `created`, MemoryService delete hooks subtract (delete_memory / delete_session cascade
            # / episode re-inference replace), and a count_rows predicate-pushdown recount (reads
            # only the payload_json column) self-heals drift on a daily interval -- mem0 infer DELETE
            # events carry no metadata, so that path stays uncovered by hooks. The full pool fetch
            # now happens only when the gate passes (clustering needs the episodes anyway).
            self._track(phase="rules", session_id=None)
            buckets = state.get("ep_count_by_device")
            min_cluster = self._rules_cfg.get("min_cluster", 3)
            recount_due = time.time() - state.get("last_ep_recount", 0) > self._rules_cfg.get(
                "recount_interval_seconds", 86400
            )
            if buckets is None or recount_due:
                # Initialization (old state without the counter) doubles as the first recount
                pre_recount_pending = self._pending_ep_delta
                try:
                    recount_total = await self._service.count_episode_memories(self._uid)
                except Exception:
                    recount_total = None
                    logger.warning("episode counter recount failed", exc_info=True)
                if recount_total is not None:
                    buckets = dict(buckets or {})
                    others = sum(v for k, v in buckets.items() if k != self._device_id)
                    buckets[self._device_id] = recount_total - others
                    state["ep_count_by_device"] = buckets
                    state["last_ep_recount"] = time.time()
                    # Deltas pending BEFORE the snapshot: their deletes already committed
                    # (hook fires post-delete) so they are excluded from T -> drop them.
                    # Deltas arriving during the recount await survive for the fold below
                    # (their deletes may postdate the snapshot).
                    self._pending_ep_delta -= pre_recount_pending
                    ep_counter_changed = True
            if buckets is None:
                # Counter never initialized and recount unavailable: preserve old failure semantics
                rules_out = {"ran": False, "reason": "episode count backend error, skip this round"}
            else:
                if self._pending_ep_delta:
                    buckets[self._device_id] = buckets.get(self._device_id, 0) + self._pending_ep_delta
                    self._pending_ep_delta = 0
                    ep_counter_changed = True
                ep_est = sum(buckets.values())
                prev_ep_count = state.get("rules_episode_count", 0)
                if ep_est - prev_ep_count >= min_cluster:
                    try:
                        all_mem = await self._service.get_all_memories(self._uid)
                    except Exception:
                        rules_out = {"ran": False, "reason": "episode pool fetch backend error, skip this round"}
                    else:
                        rules_out = await self._rules_pass(state, max_window=None, memories=all_mem)
                        # Baseline = count at last EXECUTED pass (comment semantics: growth
                        # accumulates across rounds until min_cluster). Advancing it every
                        # round instead would starve rules under slow episode growth; a
                        # declined pass (ran=False) keeps the baseline for next-round retry.
                        if rules_out.get("ran"):
                            state["rules_episode_count"] = ep_est
                            # Must persist even when generalized=0 (steady-state: pass runs,
                            # all fingerprints known): otherwise the file keeps the stale
                            # baseline and the pass re-fires every round
                            ep_counter_changed = True
                else:
                    rules_out = {
                        "ran": False,
                        "reason": f"insufficient new episodes ({ep_est - prev_ep_count}<{min_cluster})",
                    }
            # Rules results persisted first: mem0 already written; if subsequent tasks phase crashes, rules_state not lost
            # (otherwise next round fingerprint unregistered, relies only on _write_rule_persistently dedup backfill)
            if rules_out.get("generalized") or rules_out.get("merged"):
                await self._save_state(state)
            if not force and self._usage:
                self._usage.s3_guard()
            # Directive mode pass (p7-s3): auto_capture -> clustering -> dedicated DIRECTIVE_PROMPT -> rules
            # Auto-capture counter gate (F1, 2026-12-03): mirrors the episode counter gate
            # above. The per-round unconditional full-pool fetch (~2.5GB vector+payload pull
            # every idle cycle, ~888GB/day on a 21MB table) is replaced by a maintained
            # per-device counter in state["ac_count_by_device"]: MemoryService add/delete
            # hooks report +/- deltas (plugins write auto_captures via add_messages; deletes
            # fire post-delete), and a count_rows predicate-pushdown recount self-heals
            # drift daily. The full pool fetch now happens only when the gate passes
            # (clustering needs the captures anyway).
            self._track(phase="directives")
            ac_buckets = state.get("ac_count_by_device")
            min_cluster = self._rules_cfg.get("min_cluster", 3)
            ac_recount_due = time.time() - state.get("last_ac_recount", 0) > self._rules_cfg.get(
                "recount_interval_seconds", 86400
            )
            if ac_buckets is None or ac_recount_due:
                # Initialization (old state without the counter) doubles as the first recount
                pre_recount_ac_pending = self._pending_ac_delta
                try:
                    ac_recount_total = await self._service.count_auto_capture_memories(self._uid)
                except Exception:
                    ac_recount_total = None
                    logger.warning("auto_capture counter recount failed", exc_info=True)
                if ac_recount_total is not None:
                    ac_buckets = dict(ac_buckets or {})
                    ac_others = sum(v for k, v in ac_buckets.items() if k != self._device_id)
                    ac_buckets[self._device_id] = ac_recount_total - ac_others
                    state["ac_count_by_device"] = ac_buckets
                    state["last_ac_recount"] = time.time()
                    # Deltas pending BEFORE the snapshot: their deletes already committed
                    # (hook fires post-delete) so they are excluded from T -> drop them.
                    # Deltas arriving during the recount await survive for the fold below
                    # (their deletes may postdate the snapshot).
                    self._pending_ac_delta -= pre_recount_ac_pending
                    ac_counter_changed = True
            if ac_buckets is None:
                # Counter never initialized and recount unavailable: preserve old failure semantics
                directives_out = {"ran": False, "reason": "auto_capture count backend error, skip this round"}
            else:
                if self._pending_ac_delta:
                    ac_buckets[self._device_id] = ac_buckets.get(self._device_id, 0) + self._pending_ac_delta
                    self._pending_ac_delta = 0
                    ac_counter_changed = True
                ac_est = sum(ac_buckets.values())
                prev_ac_count = state.get("directives_ac_count", 0)
                if ac_est - prev_ac_count >= min_cluster:
                    try:
                        all_mem = await self._service.get_all_memories(self._uid)
                    except Exception:
                        directives_out = {
                            "ran": False,
                            "reason": "auto_capture pool fetch backend error, skip this round",
                        }
                    else:
                        directives_out = await self._directives_pass(state, memories=all_mem)
                        # Baseline = count at last EXECUTED pass (growth accumulates across
                        # rounds until min_cluster). Advancing it every round instead would
                        # starve directives under slow capture growth; a declined pass
                        # (ran=False) keeps the baseline for next-round retry. Mirrors the
                        # rules gate baseline semantics.
                        if directives_out.get("ran"):
                            state["directives_ac_count"] = ac_est
                            # Must persist even when generalized=0 (steady-state: pass runs,
                            # all fingerprints known): otherwise the file keeps the stale
                            # baseline and the pass re-fires every round
                            ac_counter_changed = True
                else:
                    directives_out = {
                        "ran": False,
                        "reason": f"insufficient new auto_captures ({ac_est - prev_ac_count}<{min_cluster})",
                    }
            if directives_out.get("generalized"):
                await self._save_state(state)
            if not force and self._usage:
                self._usage.s3_guard()
            # Profile pass (phase 2, pland #34): per-entity persona pages, default disabled
            self._track(phase="profiles")
            profiles_out = await self._profiles_pass(state)
            if profiles_out.get("generated") or profiles_out.get("candidates") or profiles_out.get("refreshed"):
                await self._save_state(state)
            if not force and self._usage:
                self._usage.s3_guard()
            # Tasks checkpoint pass (p7-s2): interrupted session snapshot/completion deletion, same window alongside
            self._track(phase="tasks")
            tasks_out = await self._tasks_pass(state)
        except S3BudgetExceeded:
            # S3 soft quota hit mid-round: keep completed sessions, leave the in-flight one
            # pending, and skip the remaining S3-heavy passes until the quota resets.
            s3_aborted = True
            logger.warning("consolidation round aborted mid-way: daily S3 budget exceeded")
        except BudgetExceeded:
            # Daily budget hit mid-round: already-processed sessions keep their marks; the
            # session in flight stays pending (unmarked) and unfinished passes resume next round.
            budget_aborted = True
            logger.warning("consolidation round aborted mid-way: daily token budget exceeded")
        if (
            processed
            or rules_out.get("generalized")
            or rules_out.get("merged")
            or directives_out.get("generalized")
            or profiles_out.get("generated")
            or profiles_out.get("candidates")
            or profiles_out.get("refreshed")
            or tasks_out.get("snapshotted")
            or tasks_out.get("completed")
            # Episode counter state updates (bucket delta fold / recount correction /
            # rules-gate baseline advance) must persist even when nothing else this
            # round warranted a save
            or ep_counter_changed
            or ac_counter_changed
        ):
            await self._save_state(state)
        out = {
            "ran": bool(
                processed
                or rules_out.get("generalized")
                or rules_out.get("merged")
                or directives_out.get("generalized")
                or profiles_out.get("generated")
                or profiles_out.get("candidates")
                or profiles_out.get("refreshed")
                or tasks_out.get("snapshotted")
                or tasks_out.get("completed")
            ),
            "batch": processed,
            "pending": len(pending),
            "episodes": sum(r.get("episodes", 0) for r in results),
            "results": [
                {
                    "session_id": r["session_id"],
                    "status": r["status"],
                    "episodes": r.get("episodes", 0),
                    "reason": r.get("reason", ""),
                }
                for r in results
            ],
            "rules": rules_out,
            "directives": directives_out,
            "profiles": profiles_out,
            "tasks": tasks_out,
        }
        if locked_skip:
            out["locked_skipped"] = locked_skip
        if s3_aborted:
            out["s3_budget_exceeded"] = True
            out["reason"] = "s3_budget_exceeded (round aborted mid-way; processed sessions kept, rest stay pending)"
        elif budget_aborted:
            out["budget_exceeded"] = True
            out["reason"] = "budget_exceeded (round aborted mid-way; processed sessions kept, rest stay pending)"
        elif not processed and not pending:
            out["reason"] = "no pending sessions"
        elif not processed:
            out["reason"] = f"all pending sessions locked by other devices ({locked_skip})"
        return out

    async def retry_failed(self, session_ids: list[str] | None = None, immediate: bool = False) -> dict:
        """Reset permanently failed sessions (status=failed, retries>=max_retries), allowing idle loop to pick up again

        session_ids=None means all permanently failed sessions; immediate=True triggers consolidation immediately after reset.
        """
        async with self._run_lock:
            state = await self._load_state()
            sessions = state.get("sessions", {})
            reset_count = 0
            failed_sids: set[str] = set()
            for sid, rec in sessions.items():
                if rec.get("status") == "failed" and rec.get("retries", 0) >= self._max_retries:
                    if session_ids is not None and sid not in session_ids:
                        continue
                    rec["retries"] = 0
                    rec["status"] = "retry"
                    self._touched_sids.add(sid)
                    reset_count += 1
                    failed_sids.add(sid)
            if session_ids is not None:
                not_found = [s for s in session_ids if s not in failed_sids]
                if not_found:
                    return {"reset": reset_count, "sids": list(failed_sids), "not_found": not_found}
            if reset_count > 0:
                await self._save_state(state)
        if immediate and reset_count > 0:
            # Async trigger (same semantics as /consolidate/trigger): synchronous batch run would time out
            # CLI HTTP long connection (rules generalization phase can exceed 600s), switch to background round + CLI
            # polling
            trig = await self.trigger()
            out = {"reset": reset_count, "sids": list(failed_sids), "triggered": trig.get("started", False)}
            if trig.get("s3_budget_exceeded"):
                out["s3_budget_exceeded"] = True
            if not trig.get("started"):
                out["trigger_reason"] = trig.get("reason", "")
                out["progress"] = trig.get("progress") or {}
            return out
        return {"reset": reset_count, "sids": list(failed_sids)}

    async def status(self) -> dict:
        state = await self._load_state()
        await self._ensure_rules_loaded(state)
        pending = await self._pending_sessions(state)
        sessions = state.get("sessions") or {}
        by_status: dict[str, int] = {}
        failures = []
        for sid, rec in sessions.items():
            by_status[rec.get("status", "?")] = by_status.get(rec.get("status", "?"), 0) + 1
            if rec.get("status") in ("failed", "retry"):
                failures.append({"session_id": sid, "status": rec.get("status"), "retries": rec.get("retries", 0)})
        idle_for = time.time() - await self._last_activity_ts()
        rules_state = state.get("rules") or {}
        # superseded entries are retired (generational write trail, pending gc cleanup), not counted as active rules
        rules_active = {k: v for k, v in rules_state.items() if v.get("status") != "superseded"}
        rules_by_polarity: dict[str, int] = {}
        for rec in rules_active.values():
            p = rec.get("polarity", "?")
            rules_by_polarity[p] = rules_by_polarity.get(p, 0) + 1
        tasks_state = state.get("tasks") or {}
        tasks_active = sum(1 for v in tasks_state.values() if v.get("status") == "in_progress")
        out = {
            "enabled": self._enabled,
            "pending": len(pending),
            "by_status": by_status,
            "failures": failures[:20],
            "totals": state.get("totals", {}),
            "rules": {
                "enabled": self._rules_cfg.get("enabled"),
                "total": len(rules_active),
                "superseded": len(rules_state) - len(rules_active),
                "by_polarity": rules_by_polarity,
            },
            "tasks": {"enabled": self._tasks_cfg.get("enabled"), "active": tasks_active},
            "last_run": state.get("last_run"),
            "last_trigger": state.get("last_trigger"),  # manual | auto
            "idle_for_seconds": int(idle_for),
            "idle_threshold": self._idle_seconds,
            "next_run": "idle threshold reached, next detection triggers"
            if idle_for >= self._idle_seconds
            else f"approx {int(self._idle_seconds - idle_for)}s later (if no new activity)",
        }
        if self._progress is not None:
            out["running"] = dict(self._progress)
        if self._usage:
            out["s3_budget"] = self._usage.s3_budget()
        return out

    async def gc(self, dry_run: bool = True) -> dict:
        """State zombie entry cleanup (F6 #15): rules entries that are superseded or rule_id 404,
        tasks entries that are in_progress but task_id 404 orphan.

        Delete intent cannot propagate through _save_state union merge (deleted keys revive), so use independent CAS
        read-modify-write for full state. Idempotent and repeatable; dry_run reports only, does not persist.
        """
        state = await self._load_state()
        await self._ensure_rules_loaded(state)
        rules_state = state.get("rules") or {}
        tasks_state = state.get("tasks") or {}

        async def _missing(memory_id: str | None) -> bool:
            if not memory_id:
                return True
            mem = await asyncio.to_thread(self._service._memory.get, memory_id)
            return mem is None

        pruned_rules = {}  # fp -> reason (superseded / rule_id 404)
        for fp, rec in rules_state.items():
            if rec.get("status") == "superseded":
                pruned_rules[fp] = "superseded"
            elif await _missing(rec.get("rule_id")):
                pruned_rules[fp] = "rule_id 404"
        pruned_tasks = {}  # sid -> reason
        for sid, rec in tasks_state.items():
            # done cards are deleted on completion (by design), only clean in_progress orphans
            if rec.get("status") == "in_progress" and await _missing(rec.get("task_id")):
                pruned_tasks[sid] = "task_id 404"

        plan = {
            "dry_run": dry_run,
            "rules_pruned": pruned_rules,
            "tasks_pruned": pruned_tasks,
            "rules_remaining": len(rules_state) - len(pruned_rules),
            "tasks_remaining": len(tasks_state) - len(pruned_tasks),
        }
        if dry_run or (not pruned_rules and not pruned_tasks):
            return plan

        # Independent CAS write: replay pruning on the latest main state (legacy rules +
        # tasks) and on each touched v2 shard (2c). 3 retries on conflict, same strategy
        # as _save_state.
        any_attempted = False  # at least one file needed a prune write
        any_landed = False  # at least one prune write actually persisted
        target = "consolidation/state.json"
        for _ in range(3):
            try:
                content, etag = await self._storage.read_with_etag(target)
                remote = json.loads(content)
            except (FileNotFoundError, json.JSONDecodeError):
                logger.info("gc: %s absent/invalid, nothing to prune", target)
                break
            changed = False
            for fp in pruned_rules:
                if (remote.get("rules") or {}).pop(fp, None) is not None:
                    changed = True
            for sid in pruned_tasks:
                if (remote.get("tasks") or {}).pop(sid, None) is not None:
                    changed = True
            if not changed:
                break
            any_attempted = True
            body = json.dumps(remote, ensure_ascii=False, indent=2)
            if etag is None:
                if await self._storage.put_if_absent(target, body):
                    any_landed = True
                    break
                continue
            ok, _ = await self._storage.put_if_match(target, body, etag)
            if ok:
                any_landed = True
                logger.info(
                    "gc: pruned %d legacy rules + %d tasks from %s",
                    len(pruned_rules),
                    len(pruned_tasks),
                    target,
                )
                break
        else:
            logger.warning("gc merge write 3 collisions on %s (abandon this round, retry idempotent)", target)
            return {**plan, "written": False, "error": "CAS conflict"}

        shards: dict[int, set[str]] = {}
        for fp in pruned_rules:
            shards.setdefault(self._rule_shard_id(fp), set()).add(fp)
        for shard_id, fps in sorted(shards.items()):
            path = self._rule_shard_path(shard_id)
            for _ in range(3):
                try:
                    content, etag = await self._storage.read_with_etag(path)
                    remote = self._decode_shard_body(content)
                except (FileNotFoundError, json.JSONDecodeError):
                    logger.info("gc: %s absent/invalid, nothing to prune", path)
                    break
                changed = False
                for fp in fps:
                    if remote.pop(fp, None) is not None:
                        changed = True
                if not changed:
                    break
                any_attempted = True
                body = self._encode_shard_body(shard_id, remote)
                if etag is None:
                    if await self._storage.put_if_absent(path, body):
                        any_landed = True
                        self._rules_shard_cache[shard_id] = remote
                        self._rules_shard_etags[shard_id] = await self._head_optional(path)
                        break
                    continue
                ok, new_etag = await self._storage.put_if_match(path, body, etag)
                if ok:
                    any_landed = True
                    self._rules_shard_cache[shard_id] = remote
                    self._rules_shard_etags[shard_id] = new_etag or None
                    logger.info("gc: pruned %d rules from rules-v2 shard %02x", len(fps), shard_id)
                    break
            else:
                logger.warning("gc merge write 3 collisions on %s (abandon this round, retry idempotent)", path)
                return {**plan, "written": False, "error": "CAS conflict"}
            if self._rules_cache is not None:
                for fp in fps:
                    self._rules_cache.pop(fp, None)
        # written is True only when something landed or nothing needed pruning anywhere;
        # a vanish/delete race between load and write (no CAS landed) must not be reported
        # as persisted.
        return {**plan, "written": any_landed or not any_attempted}

    @staticmethod
    def _effective_sleep(interval: float, streak: int, cap: float) -> float:
        """Idle backoff (F3): exponential growth capped at `cap`; streak clamped to 4
        doublings so the exponent stays small and predictable."""
        return min(interval * (2 ** min(streak, 4)), cap)

    async def _run_loop(self):
        # F3 idle backoff: consecutive no-work rounds stretch the sleep interval
        # exponentially (60s -> capped at idle_backoff_max_seconds, default 600s). Reset
        # happens at loop level whenever sync activity advances (even when the idle gate
        # blocks the round from running -- otherwise post-activity latency would double
        # up to ~1200s). Manual triggers do not touch the streak (progress mechanism is
        # independent); a productive trigger followed by idle auto rounds simply resumes
        # backoff from the current streak.
        prev_activity: float | None = None
        streak = 0
        while not self._stop.is_set():
            try:
                if self._usage and self._usage.s3_exceeded():
                    # Paused by S3 soft quota: avoid cursor/state S3 reads entirely; wake
                    # at the base interval so the next UTC day resumes promptly.
                    streak = 0
                else:
                    # Idle pre-check: threshold not met, skip progress to avoid flickering active in status query
                    activity_ts = await self._last_activity_ts()
                    if prev_activity is not None and activity_ts != prev_activity:
                        streak = 0  # New sync activity: reset backoff at loop level
                    prev_activity = activity_ts
                    idle_for = time.time() - activity_ts
                    if idle_for >= self._idle_seconds and self._progress is None and not self._run_lock.locked():
                        self._progress = self._new_progress("auto")
                        try:
                            result = await self.consolidate_batch(force=False, trigger="auto")
                            if result.get("ran"):
                                logger.info(f"Consolidation round completed: {result}")
                            # ran=True <=> the round produced work (see consolidate_batch out
                            # assembly); productive rounds reset, empty rounds stretch the
                            # sleep interval
                            streak = 0 if result.get("ran") or result.get("s3_budget_exceeded") else streak + 1
                        finally:
                            self._progress = None
            except Exception as e:
                logger.warning(f"Consolidation round exception (continues next round): {e}")
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self._effective_sleep(self._interval, streak, self._idle_backoff_max)
                )
            except TimeoutError:
                pass
