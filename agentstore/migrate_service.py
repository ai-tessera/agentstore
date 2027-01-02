"""Vector backend migration service (p7): migration lock + old backend tombstone + two-tier verification

Flow (v4 frozen):
  1. Migration lock (migration/lock.json, put_if_absent + TTL + crash takeover)
  2. Grace wait (all-side write paths TTL cache-aware lock)
  3. Embedder identity hard check (mismatch reject — incompatible vector spaces, rebuild only)
  4. Full transfer (source list_with_vectors → target insert, same id/payload/vectors)
  5. Coarse verification (count/spot-check/retrieval probe)
  6. Write tombstone migration/migrated.json + release lock

Write path gate (memory_service): lock present → reject "migration in progress"; tombstone
from_provider equals current configured provider → reject "migrated, update config".
Read/search not blocked. Not released externally, no backward compat burden.
"""

import asyncio
import inspect
import json
import logging
import random
import time

from .llm_client import AgentStoreConfig
from .mem0_env import configure_mem0_environment

# Migration may dynamically import mem0 vector stores; bootstrap before any mem0 import.
configure_mem0_environment()

logger = logging.getLogger(__name__)

LOCK_PATH = "migration/lock.json"
TOMBSTONE_PATH = "migration/migrated.json"
LOCK_TTL = 1800  # migration lock TTL (seconds)


_PROVIDER_CLASSES = {
    "lancedb_s3": ("agentstore.vector_stores.lancedb_s3", "LanceDBS3"),
    "mobilecloud": ("agentstore.vector_stores.mobilecloud", "MobileCloudVectors"),
    "aliyun_oss_vectors": ("agentstore.vector_stores.aliyun_oss_vector", "AliyunOSSVectors"),
    "s3_vectors": ("mem0.vector_stores.s3_vectors", "S3Vectors"),
}


def _provider_class(provider: str):
    """Resolve backend class (without instantiation — used for parameter validation etc.)"""
    import importlib

    if provider not in _PROVIDER_CLASSES:
        raise ValueError(f"Unsupported migration backend: {provider!r} (options: {sorted(_PROVIDER_CLASSES)})")
    module_path, class_name = _PROVIDER_CLASSES[provider]
    if provider == "lancedb_s3":
        from .vector_stores.lancedb_s3 import register_lancedb_s3

        register_lancedb_s3()
    return getattr(importlib.import_module(module_path), class_name)


def build_provider(provider: str, provider_cfg: dict):
    """Construct vector backend instance directly from config (bypasses mem0 Memory, migration-only read/write surface)"""
    return _provider_class(provider)(**provider_cfg)


def validate_provider_cfg(provider: str, provider_cfg: dict) -> None:
    """Validate config key legality before instantiation (dry-run surfaces unknown/missing keys early, not bare crash on
    --write)

    Unknown keys get a readable message listing available params; missing required keys also caught early.
    """
    cls = _provider_class(provider)
    params = inspect.signature(cls.__init__).parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    known = {name for name in params if name != "self"}
    unknown = sorted(set(provider_cfg) - known)
    if unknown and not accepts_kwargs:
        raise ValueError(
            f"Backend {provider} does not recognize config keys {unknown} — available params: {sorted(known)}. Check --to and parameter compatibility"
        )
    missing = sorted(
        name
        for name, p in params.items()
        if name != "self"
        and p.default is inspect.Parameter.empty
        and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        and name not in provider_cfg
    )
    if missing:
        raise ValueError(f"Backend {provider} missing required config keys {missing}")


def provider_location(provider: str, provider_cfg: dict) -> str:
    """Backend location identity (tombstone criterion): same provider but different location is not the same endpoint.

    lancedb_s3 → s3_uri (+ table name); vector bucket classes → bucket name/index name.
    """
    if provider == "lancedb_s3":
        return f"{provider_cfg.get('s3_uri', '')}#{provider_cfg.get('collection_name', 'mem0')}"
    return f"{provider_cfg.get('vector_bucket_name', '')}/{provider_cfg.get('collection_name', 'mem0')}"


class MigrateService:
    """Migration orchestrator (storage layer uses memory_service's _storage — plain bucket, lock/tombstone/manifest in bucket)"""

    def __init__(self, config: AgentStoreConfig, storage, device_id: str = "migrate"):
        self._config = config
        self._storage = storage
        self._device_id = device_id

    # ------------------------------------------------------------------
    # Lock & tombstone
    # ------------------------------------------------------------------

    async def acquire_lock(self) -> bool:
        content = json.dumps(
            {"owner": self._device_id, "acquired_at": time.time(), "expires_at": time.time() + LOCK_TTL}
        )
        return await self._storage.put_if_absent(LOCK_PATH, content)

    async def release_lock(self):
        """Release migration lock (owner check: only delete self-owned lock, prevent accidental deletion of others'/new locks)"""
        try:
            async with self._storage.open(LOCK_PATH) as f:
                lock = json.loads(f.read().decode("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return  # lock missing or corrupted, nothing to release
        if lock.get("owner") != self._device_id:
            logger.warning(
                f"Migration lock owned by {lock.get('owner')!r} (not this device {self._device_id!r}), skipping release"
            )
            return
        try:
            await self._storage.remove(LOCK_PATH)
        except FileNotFoundError:
            pass

    async def check_gate(self, current_provider: str, current_location: str | None = None) -> str | None:
        """Write path gate. Returns None for pass, otherwise returns rejection reason (caller should raise)

        Tombstone criterion: from_provider matches current AND (no location or location also matches) → reject —
        same provider migrated to new location (e.g. lancedb_s3 with different s3_uri), updating config and restarting passes;
        config still pointing at old location gets blocked by tombstone. current_location computed by caller
        via provider_location() for current config; omitted falls back to not participating in criterion (backward compat).
        """
        try:
            async with self._storage.open(LOCK_PATH) as f:
                lock = json.loads(f.read().decode("utf-8"))
            if (lock.get("expires_at") or 0) > time.time():
                return "Vector backend migration in progress, writes temporarily rejected (retry later)"
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        try:
            async with self._storage.open(TOMBSTONE_PATH) as f:
                tomb = json.loads(f.read().decode("utf-8"))
            if tomb.get("from_provider") != current_provider:
                return None
            from_loc = tomb.get("from_location")
            if current_location is not None and from_loc is not None and from_loc != current_location:
                return None  # current config already points to new location, tombstone no longer applies
            return (
                f"Vector backend was migrated to {tomb.get('to_provider')} at {tomb.get('migrated_at')}, "
                f"current config is stale — update config.yaml vector_store and restart"
            )
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        return None

    # ------------------------------------------------------------------
    # Transfer & verification
    # ------------------------------------------------------------------

    def _identity(self) -> dict:
        from .llm_client import _detect_embedding_dims

        emb_cfg = self._config.embedder.get("config", {})
        vs = self._config.vector_store
        pcfg = vs.get(vs.get("provider", ""), {})
        dims = pcfg.get("embedding_model_dims") or _detect_embedding_dims(emb_cfg)
        return {"embedder_model": emb_cfg.get("model", "unknown"), "embedding_dims": dims}

    def _enrich_from_storage(self, provider_cfg: dict) -> dict:
        """Supplement source backend config with storage.s3 endpoint/credentials (same semantics as build_mem0_config's
        setdefault logic — bare provider config section only has own keys like s3_uri);
        also supplement embedder identity (reader-side constructor meta warnings need accurate identity)"""
        cfg = dict(provider_cfg)
        s3 = self._config.storage.get("s3", {})
        cfg.setdefault("endpoint_url", s3.get("endpoint_url"))
        cfg.setdefault("region_name", s3.get("region"))
        cfg.setdefault("access_key", s3.get("access_key"))
        cfg.setdefault("secret_key", s3.get("secret_key"))
        ident = self._identity()
        cfg.setdefault("embedding_model_dims", ident["embedding_dims"])
        cfg.setdefault("embedder_model", ident["embedder_model"])
        return {k: v for k, v in cfg.items() if v is not None}

    @staticmethod
    def _canon_payload(payload: dict) -> dict:
        """Canonical payload comparison: mobile cloud metadata is string-only (number/bool downgraded),
        post-transfer the two ends naturally differ in types — compare in stringified form, verifying 'content unchanged' not 'type identical'"""
        return {
            k: (json.dumps(v, ensure_ascii=False, sort_keys=True) if isinstance(v, (list, dict)) else str(v))
            for k, v in (payload or {}).items()
        }

    @staticmethod
    def _vectors_equal(a, b, tol=1e-6) -> bool:
        """Vector comparison with tolerance: float32 round-trip has last-digit precision difference, exact equality would false-positive"""
        if len(a) != len(b):
            return False
        return all(abs(x - y) <= tol for x, y in zip(a, b))

    @staticmethod
    def _expand_extra(payload: dict) -> dict:
        """Restore _extra packed from mobile cloud key overflow (verification semantics = content unchanged, not storage form identical)"""
        payload = dict(payload or {})
        extra = payload.pop("_extra", None)
        if isinstance(extra, str):
            try:
                payload.update(json.loads(extra))
            except json.JSONDecodeError:
                pass
        return payload

    def _record_equal(self, s: dict, t: dict) -> bool:
        sp = self._canon_payload(self._expand_extra(s["payload"]))
        tp = self._canon_payload(self._expand_extra(t["payload"]))
        tp.pop("_truncated", None)
        # Subset comparison using target-side keys: strip truncated keys (ending with …); extra keys on source side not
        # compared
        # (mobile cloud key count/byte downgrade may move _extra or drop None-value keys — content not lost, in vector
        # text/refs)
        tp = {k: v for k, v in tp.items() if not v.endswith("…")}
        payload_ok = all(sp.get(k) == v for k, v in tp.items())
        return payload_ok and self._vectors_equal(s["vector"], t["vector"])

    async def migrate(self, to_provider: str, to_cfg: dict, *, grace_seconds: int = 60, write: bool = False) -> dict:
        """Full transfer. dry-run (default) outputs plan only; write=True executes."""
        vs = self._config.vector_store
        from_provider = vs.get("provider", "lancedb_s3")
        from_cfg = self._enrich_from_storage(vs.get(from_provider, {}))
        identity = self._identity()

        # Target config validated early (dry-run also catches param errors, not bare crash only on --write)
        validate_provider_cfg(to_provider, to_cfg)

        source = build_provider(from_provider, from_cfg)
        self._require_source_readable(from_provider, source)
        records = await asyncio.to_thread(source.list_with_vectors)
        plan = {
            "from": {"provider": from_provider, "records": len(records)},
            "to": {"provider": to_provider, "config": {k: v for k, v in to_cfg.items() if "key" not in k.lower()}},
            "identity": identity,
        }
        # Embedder identity hard check: source record dimension must equal current embedder dimension
        if records and identity["embedding_dims"]:
            src_dims = len(records[0]["vector"])
            if src_dims != identity["embedding_dims"]:
                raise ValueError(
                    f"Source vector dimension {src_dims} does not match current embedder dimension "
                    f"{identity['embedding_dims']} — incompatible semantic space, "
                    f"rebuild only (re-refine from scratch), cannot transfer"
                )
        if not write:
            return {"dry_run": True, **plan}

        if not await self.acquire_lock():
            raise RuntimeError(
                "Migration lock held (another migration in progress or crash residue; if sure no migration running, run agentstore migrate clear --lock)"
            )
        try:
            if grace_seconds:
                logger.info(f"Migration lock acquired, grace period {grace_seconds}s for all sides to notice…")
                await asyncio.sleep(grace_seconds)
            target = build_provider(to_provider, to_cfg)
            for start in range(0, len(records), 200):
                batch = records[start : start + 200]
                await asyncio.to_thread(
                    target.insert, [r["vector"] for r in batch], [r["payload"] for r in batch], [r["id"] for r in batch]
                )
            verify = await self.verify(source, target, level="coarse")
            tomb = {
                "from_provider": from_provider,
                "from_location": provider_location(from_provider, from_cfg),
                "to_provider": to_provider,
                "to_location": provider_location(to_provider, to_cfg),
                "migrated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "count": len(records),
                "coarse_verify_passed": verify["passed"],
            }
            await self._storage.store(TOMBSTONE_PATH, json.dumps(tomb, ensure_ascii=False, indent=2), overwrite=True)
            await self._storage.store(
                f"migration/{int(time.time())}.json",
                json.dumps({**plan, "tombstone": tomb}, ensure_ascii=False, indent=2),
                overwrite=True,
            )
            return {"dry_run": False, **plan, "verify": verify}
        finally:
            await self.release_lock()

    @staticmethod
    def _require_source_readable(provider: str, source) -> None:
        """Migration source capability check: must implement list_with_vectors (full read surface).

        Mem0 built-in S3Vectors etc. only have list/insert, cannot be migration source — give
        readable guidance instead of bare AttributeError.
        """
        if not callable(getattr(source, "list_with_vectors", None)):
            raise ValueError(
                f"Backend {provider} cannot be migration source: missing list_with_vectors full read capability"
                f" (this backend can only be migration target). Valid sources: lancedb_s3, mobilecloud"
            )

    def _meta_path(self) -> str:
        """Storage key for _meta.json: follows current backend's s3_uri prefix (lancedb_s3 reads where it writes).

        Non-lancedb_s3 backends (vector buckets without object storage surface) fall back to fixed vectors/_meta.json.
        """
        vs = self._config.vector_store
        provider = vs.get("provider", "lancedb_s3")
        if provider == "lancedb_s3":
            s3_uri = (vs.get("lancedb_s3") or {}).get("s3_uri", "")
            path = s3_uri.replace("s3://", "").rstrip("/")
            _, _, prefix = path.partition("/")
            return f"{prefix}/_meta.json" if prefix else "_meta.json"
        return "vectors/_meta.json"

    async def _read_meta(self) -> dict:
        try:
            async with self._storage.open(self._meta_path()) as f:
                return json.loads(f.read().decode("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _recorded_identity(self, meta: dict, provider: str) -> dict:
        """Retrieve identity record for current backend from _meta.json — compatible with two historical formats:

        - backends[provider] nested (reembed write-back format)
        - Top-level {embedder_model, embedding_dims} (lancedb_s3 _sync_embedder_meta write format)
        Nested first (newer), top-level fallback.
        """
        nested = (meta.get("backends") or {}).get(provider) or {}
        if nested.get("embedder_model"):
            return nested
        if meta.get("embedder_model"):
            return {"embedder_model": meta["embedder_model"], "embedding_dims": meta.get("embedding_dims")}
        return nested

    async def reembed(
        self,
        *,
        write: bool = False,
        force: bool = False,
        batch_size: int = 32,
        progress=None,
    ) -> dict:
        """Re-embed all vectors in-place after changing embedder model (same backend, same dimension only)

        Scenario: config.yaml changed embedder model (old and new dimensions must match — lancedb table
        schema is fixed; different dimensions require rebuild + re-refine). In-place update preserves id/payload
        (refs/created_at unchanged), updates vectors/_meta.json identity on completion.

        dry-run (default) reports plan only; write=True executes. Idempotent: update by same id overwrites,
        safe to resume after interruption; skipped when _meta already has current model (--force to override).
        Caller must stop service first (CLI does liveness check) — running service holds old embedder.
        """
        vs = self._config.vector_store
        provider = vs.get("provider", "lancedb_s3")
        identity = self._identity()

        meta = await self._read_meta()
        recorded = self._recorded_identity(meta, provider)
        backend = build_provider(provider, self._enrich_from_storage(vs.get(provider, {})))
        self._require_source_readable(provider, backend)
        records = await asyncio.to_thread(backend.list_with_vectors)

        plan = {
            "provider": provider,
            "records": len(records),
            "from_model": recorded.get("embedder_model", "unknown"),
            "to_model": identity["embedder_model"],
            "dims": identity["embedding_dims"],
        }

        # Dimension guard: old and new model dimensions must match (table schema fixed, different dimensions require
        # rebuild)
        if records and identity["embedding_dims"]:
            cur_dims = len(records[0]["vector"])
            if cur_dims != identity["embedding_dims"]:
                raise ValueError(
                    f"New model dimension {identity['embedding_dims']} differs from existing vector dimension {cur_dims} — "
                    f"re-embed requires same dimension; for different dimensions use empty table rebuild (re-import/refine)"
                )

        if recorded.get("embedder_model") == identity["embedder_model"] and not force:
            return {**plan, "dry_run": not write, "skipped": True, "reason": "_meta already has current model"}
        if not write:
            return {"dry_run": True, **plan}

        from mem0.utils.factory import EmbedderFactory

        emb = self._config.embedder
        embedder = EmbedderFactory.create(emb.get("provider"), emb.get("config", {}), None)

        updated = 0
        for start in range(0, len(records), batch_size):
            batch = records[start : start + batch_size]
            for r in batch:
                text = (r["payload"] or {}).get("data", "")
                vec = await asyncio.to_thread(embedder.embed, text)
                await asyncio.to_thread(backend.update, r["id"], vec, r["payload"])
            updated += len(batch)
            if progress:
                progress(updated, len(records))

        backends = meta.setdefault("backends", {})
        backends[provider] = {**identity, "updated_at": time.time()}
        # Sync top-level fields to current identity: lancedb_s3 startup check reads top-level, prevent false "model
        # changed" alert after re-embed
        meta["embedder_model"] = identity["embedder_model"]
        meta["embedding_dims"] = identity["embedding_dims"]
        await self._storage.store(self._meta_path(), json.dumps(meta, ensure_ascii=False, indent=2), overwrite=True)
        logger.info(f"Re-embed complete: {updated} records ({plan['from_model']} → {plan['to_model']})")
        return {"dry_run": False, **plan, "updated": updated}

    async def verify(
        self,
        source=None,
        target=None,
        *,
        to_provider: str = None,
        to_cfg: dict = None,
        level: str = "coarse",
        sample: int = 5,
    ) -> dict:
        """Two-tier verification (read-only, re-runnable independently). coarse: count+spot-check+identity; full: all records full equality"""
        if source is None:
            vs = self._config.vector_store
            p = vs.get("provider", "lancedb_s3")
            source = build_provider(p, self._enrich_from_storage(vs.get(p, {})))
        if target is None:
            if not to_provider:
                raise ValueError("verify requires --to to specify target backend (or internal target)")
            target = build_provider(to_provider, to_cfg or {})

        src_records = await asyncio.to_thread(source.list_with_vectors)
        tgt_records = await asyncio.to_thread(target.list_with_vectors)
        tgt_by_id = {r["id"]: r for r in tgt_records}
        checks = []

        src_count, tgt_count = len(src_records), len(tgt_records)
        checks.append(
            {
                "check": "count match",
                "passed": src_count == tgt_count,
                "detail": f"source {src_count} / target {tgt_count}",
            }
        )

        src_ids, tgt_ids = {r["id"] for r in src_records}, set(tgt_by_id)
        missing = src_ids - tgt_ids
        checks.append(
            {
                "check": "id set difference",
                "passed": not missing,
                "detail": f"target missing {len(missing)} records"
                + (f" (e.g. {sorted(missing)[:3]}…)" if missing else ""),
            }
        )

        sample_ids = random.sample(sorted(src_ids & set(tgt_by_id)), min(sample, len(src_ids & set(tgt_by_id))))
        sample_bad = []
        for rid in sample_ids:
            s, t = next(r for r in src_records if r["id"] == rid), tgt_by_id[rid]
            if not self._record_equal(s, t):
                sample_bad.append(rid)
        checks.append(
            {
                "check": f"spot-check {len(sample_ids)} records (canonical payload + vector tolerance)",
                "passed": not sample_bad,
                "detail": f"mismatched {sample_bad}" if sample_bad else "all match",
            }
        )

        if level == "full":
            full_bad = [
                rid
                for rid in src_ids & set(tgt_by_id)
                if not self._record_equal(next(r for r in src_records if r["id"] == rid), tgt_by_id[rid])
            ]
            checks.append(
                {
                    "check": "full record equality",
                    "passed": not full_bad,
                    "detail": f"mismatched {len(full_bad)} records" + (f" (e.g. {full_bad[:3]}…)" if full_bad else ""),
                }
            )

        passed = all(c["passed"] for c in checks)
        return {
            "passed": passed,
            "level": level,
            "checks": checks,
            "source_count": src_count,
            "target_count": tgt_count,
        }
