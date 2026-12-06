"""Migration service tests (p7 lock+tombstone two-phase, all-deterministic fakes, no network)

Covers: dry-run preview no persistence, --write transfer (lock→transfer→verify→tombstone→release),
coarse/full two-level verification and diff detection, embedder dimension mismatch rejection,
write path gate (migration lock blocks writes / tombstone blocks old provider / TTL cache).
"""

import json
import os

import pytest

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

import agentstore.migrate_service as ms
from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.migrate_service import MigrateService
from agentstore.storage.factory import get_file_storage


class FakeBackend:
    """In-memory vector backend (list_with_vectors/insert/get/update all implemented)"""

    def __init__(self, records=None):
        self._records = {r["id"]: r for r in (records or [])}

    def list_with_vectors(self):
        return list(self._records.values())

    def insert(self, vectors, payloads=None, ids=None):
        for i, vid in enumerate(ids):
            self._records[vid] = {"id": vid, "vector": list(vectors[i]), "payload": payloads[i] if payloads else {}}

    def update(self, vector_id, vector=None, payload=None):
        self._records[vector_id] = {"id": vector_id, "vector": list(vector), "payload": payload or {}}

    def get(self, vector_id):
        return self._records.get(vector_id)


def _records(n=6, dims=4):
    return [
        {"id": f"m{i}", "vector": [float(i), 0.1, 0.2, 0.3][:dims], "payload": {"type": "episode", "n": str(i)}}
        for i in range(n)
    ]


@pytest.fixture
def env(tmp_path, monkeypatch):
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
    svc = MigrateService(config, storage)
    monkeypatch.setattr(svc, "_identity", lambda: {"embedder_model": "m", "embedding_dims": 4})
    return svc, storage


class TestMigrate:
    @pytest.mark.asyncio
    async def test_dry_run_writes_nothing(self, env, monkeypatch):
        svc, storage = env
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: FakeBackend(_records()))
        out = await svc.migrate("mobilecloud", {"vector_bucket_name": "b"}, write=False)
        assert out["dry_run"] and out["from"]["records"] == 6
        # dry-run doesn't write tombstone/lock
        for path in (ms.TOMBSTONE_PATH, ms.LOCK_PATH):
            with pytest.raises(FileNotFoundError):
                async with storage.open(path) as f:
                    f.read()

    @pytest.mark.asyncio
    async def test_write_copies_and_tombstones(self, env, monkeypatch):
        svc, storage = env
        source, target = FakeBackend(_records()), FakeBackend()
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: source if p == "qdrant" else target)
        out = await svc.migrate("mobilecloud", {"vector_bucket_name": "b"}, grace_seconds=0, write=True)
        assert out["verify"]["passed"]
        assert len(target._records) == 6
        assert target._records["m3"]["vector"] == [3.0, 0.1, 0.2, 0.3]
        async with storage.open(ms.TOMBSTONE_PATH) as f:
            tomb = json.loads(f.read().decode())
        assert tomb["from_provider"] == "qdrant" and tomb["to_provider"] == "mobilecloud"
        assert tomb["count"] == 6
        assert await svc.check_gate("qdrant") is not None  # Tombstone blocks writes to old provider
        with pytest.raises(FileNotFoundError):  # Lock released
            async with storage.open(ms.LOCK_PATH) as f:
                f.read()

    @pytest.mark.asyncio
    async def test_dims_mismatch_refused(self, env, monkeypatch):
        svc, _ = env
        bad = [{"id": "x", "vector": [1.0] * 8, "payload": {}}]  # 8 dims ≠ config 4 dims
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: FakeBackend(bad))
        with pytest.raises(ValueError, match="incompatible semantic space"):
            await svc.migrate("mobilecloud", {"vector_bucket_name": "b"}, write=True)

    @pytest.mark.asyncio
    async def test_verify_detects_missing(self, env):
        svc, _ = env
        source, target = FakeBackend(_records()), FakeBackend(_records()[:-1])  # One missing
        report = await svc.verify(source, target, level="full")
        assert not report["passed"]
        assert any("id set difference" in c["check"] and not c["passed"] for c in report["checks"])
        assert any("full record equality" in c["check"] for c in report["checks"])  # full level active

    @pytest.mark.asyncio
    async def test_verify_coarse_pass(self, env):
        svc, _ = env
        same = _records()
        report = await svc.verify(FakeBackend(same), FakeBackend(same))
        assert report["passed"] and report["level"] == "coarse"


class TestWriteGate:
    def _svc(self, tmp_path):
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        svc = MemoryService(config)
        svc._storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        svc._gate_cache = None
        return svc

    @pytest.mark.asyncio
    async def test_lock_blocks_write(self, tmp_path):
        svc = self._svc(tmp_path)
        lock = {"owner": "other-device", "expires_at": 9999999999}
        await svc._storage.store(ms.LOCK_PATH, json.dumps(lock), overwrite=True)
        with pytest.raises(RuntimeError, match="migration in progress"):
            await svc._check_migration_gate()

    @pytest.mark.asyncio
    async def test_tombstone_blocks_old_provider(self, tmp_path):
        svc = self._svc(tmp_path)
        tomb = {"from_provider": "qdrant", "to_provider": "mobilecloud", "migrated_at": "2026-10-27"}
        await svc._storage.store(ms.TOMBSTONE_PATH, json.dumps(tomb), overwrite=True)
        with pytest.raises(RuntimeError, match="stale"):
            await svc._check_migration_gate()

    @pytest.mark.asyncio
    async def test_no_markers_passes_and_caches(self, tmp_path):
        svc = self._svc(tmp_path)
        assert await svc._check_migration_gate() is None
        # Second call uses cache (within TTL), even if markers written now won't be detected (design behavior: 60s detection window)
        lock = {"owner": "x", "expires_at": 9999999999}
        await svc._storage.store(ms.LOCK_PATH, json.dumps(lock), overwrite=True)
        assert await svc._check_migration_gate() is None

    @pytest.mark.asyncio
    async def test_expired_lock_passes(self, tmp_path):
        svc = self._svc(tmp_path)
        lock = {"owner": "crashed-device", "expires_at": 1}  # Long expired
        await svc._storage.store(ms.LOCK_PATH, json.dumps(lock), overwrite=True)
        assert await svc._check_migration_gate() is None


class FakeEmbedder:
    """Deterministic fake embedder: vector first dim = text length (verifies "changed vector" not just copy old values)"""

    def embed(self, text):
        return [float(len(text)), 1.0, 2.0, 3.0]


class TestReembed:
    """Swap model in-place re-embed: dry-run no-op, write replaces vector keeps id/payload, _meta updated, idempotent skip, different dimensions rejected"""

    def _backend(self):
        return FakeBackend(
            [
                {"id": "a", "vector": [0.0, 0.0, 0.0, 0.0], "payload": {"data": "文本甲", "hash": "h1"}},
                {"id": "b", "vector": [0.0, 0.0, 0.0, 0.0], "payload": {"data": "文本乙乙乙", "hash": "h2"}},
            ]
        )

    @pytest.mark.asyncio
    async def test_dry_run_and_write_and_idempotent(self, env, monkeypatch):
        svc, storage = env
        backend = self._backend()
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: backend)

        # Match real signature arity (provider_name, config, vector_config), prevent CLI live arity drift
        def _fake_create(provider_name, config, vector_config):
            return FakeEmbedder()

        monkeypatch.setattr("mem0.utils.factory.EmbedderFactory.create", _fake_create)

        plan = await svc.reembed(write=False)
        assert plan["dry_run"] and plan["records"] == 2
        assert backend.get("a")["vector"] == [0.0, 0.0, 0.0, 0.0]  # dry-run unchanged

        out = await svc.reembed(write=True)
        assert out["updated"] == 2
        assert backend.get("a")["vector"][0] == float(len("文本甲"))  # Vector recomputed with new embedder
        assert backend.get("a")["payload"]["hash"] == "h1"  # Payload/references unchanged
        async with storage.open("vectors/_meta.json") as f:
            meta = json.loads(f.read().decode())
        assert meta["backends"]["qdrant"]["embedder_model"] == "m"

        again = await svc.reembed(write=True)  # Idempotent: _meta already matches → skip
        assert again.get("skipped") is True

    @pytest.mark.asyncio
    async def test_dims_mismatch_rejected(self, env, monkeypatch):
        svc, _ = env
        backend = FakeBackend([{"id": "a", "vector": [0.0] * 8, "payload": {"data": "x"}}])  # 8 dims vs identity 4 dims
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: backend)
        with pytest.raises(ValueError, match="dimension"):
            await svc.reembed(write=True)


class NoReadBackend:
    """Backend missing list_with_vectors (simulating mem0 built-in S3Vectors — can only be target)"""

    def insert(self, vectors, payloads=None, ids=None):
        pass


class TestSourceCapability:
    """#29: source capability check — backend missing list_with_vectors used as source gives Chinese error message instead of bare AttributeError"""

    @pytest.mark.asyncio
    async def test_migrate_source_without_list_refused(self, env, monkeypatch):
        svc, _ = env
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: NoReadBackend())
        with pytest.raises(ValueError, match="cannot be migration source"):
            await svc.migrate("mobilecloud", {"vector_bucket_name": "b"}, write=True)

    @pytest.mark.asyncio
    async def test_reembed_source_without_list_refused(self, env, monkeypatch):
        svc, _ = env
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: NoReadBackend())
        with pytest.raises(ValueError, match="cannot be migration source"):
            await svc.reembed(write=False)

    def test_real_s3_vectors_has_no_list_with_vectors(self):
        from mem0.vector_stores.s3_vectors import S3Vectors

        assert not hasattr(S3Vectors, "list_with_vectors")
        assert hasattr(S3Vectors, "insert")  # But can be target


class TestTargetCfgValidation:
    """#24: dry-run phase validates target config (unknown keys / missing required keys give Chinese error, no longer bare crash only on --write)"""

    def test_unknown_key_rejected(self):
        with pytest.raises(ValueError, match="does not recognize config keys"):
            ms.validate_provider_cfg("lancedb_s3", {"vector_bucket_name": "b", "s3_uri": "s3://x/y/"})

    def test_missing_required_key_rejected(self):
        with pytest.raises(ValueError, match="missing required config keys"):
            ms.validate_provider_cfg("lancedb_s3", {"collection_name": "mem0"})

    def test_valid_cfg_passes(self):
        ms.validate_provider_cfg("lancedb_s3", {"s3_uri": "s3://x/y/", "collection_name": "mem0"})
        ms.validate_provider_cfg("mobilecloud", {"vector_bucket_name": "b"})

    def test_unknown_provider_rejected(self):
        with pytest.raises(ValueError, match="Unsupported migration backend"):
            ms.validate_provider_cfg("not_a_backend", {})

    @pytest.mark.asyncio
    async def test_dry_run_also_validates_target(self, env, monkeypatch):
        """dry-run no longer falsely green: target param errors caught during preview phase"""
        svc, _ = env
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: FakeBackend(_records()))
        with pytest.raises(ValueError, match="does not recognize config keys"):
            await svc.migrate("lancedb_s3", {"vector_bucket_name": "b"}, write=False)


class TestTombstoneLocation:
    """#23: tombstone check by location identity comparison — same provider different location passes, old location still blocked"""

    @pytest.mark.asyncio
    async def test_same_provider_new_location_passes(self, tmp_path):
        storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        svc = MigrateService(config, storage)
        tomb = {
            "from_provider": "lancedb_s3",
            "from_location": "s3://bucket/old/#mem0",
            "to_provider": "lancedb_s3",
            "to_location": "s3://bucket/new/#mem0",
            "migrated_at": "2026-11-09",
        }
        await storage.store(ms.TOMBSTONE_PATH, json.dumps(tomb), overwrite=True)
        # Current config already points to new location → allow
        assert await svc.check_gate("lancedb_s3", "s3://bucket/new/#mem0") is None
        # Current config still points to old location → block
        assert await svc.check_gate("lancedb_s3", "s3://bucket/old/#mem0") is not None

    @pytest.mark.asyncio
    async def test_legacy_tombstone_without_location_blocks(self, tmp_path):
        """Legacy format tombstone (no location field) keeps old behavior: same provider = blocked"""
        storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        svc = MigrateService(config, storage)
        tomb = {"from_provider": "qdrant", "to_provider": "mobilecloud", "migrated_at": "2026-10-27"}
        await storage.store(ms.TOMBSTONE_PATH, json.dumps(tomb), overwrite=True)
        assert await svc.check_gate("qdrant", "any-location") is not None

    @pytest.mark.asyncio
    async def test_migrate_writes_location_in_tombstone(self, env, monkeypatch):
        svc, storage = env
        source, target = FakeBackend(_records()), FakeBackend()
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: source if p == "qdrant" else target)
        await svc.migrate("mobilecloud", {"vector_bucket_name": "b"}, grace_seconds=0, write=True)
        async with storage.open(ms.TOMBSTONE_PATH) as f:
            tomb = json.loads(f.read().decode())
        assert tomb["from_location"] and tomb["to_location"]
        assert tomb["to_location"].startswith("b/")

    def test_provider_location_shapes(self):
        assert ms.provider_location("lancedb_s3", {"s3_uri": "s3://b/p/", "collection_name": "c"}) == "s3://b/p/#c"
        assert ms.provider_location("mobilecloud", {"vector_bucket_name": "b"}) == "b/mem0"


class TestReleaseLockOwner:
    """#28: release_lock owner check — only release locks you hold"""

    @pytest.mark.asyncio
    async def test_release_own_lock(self, tmp_path):
        storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        svc = MigrateService(config, storage, device_id="owner-a")
        assert await svc.acquire_lock()
        await svc.release_lock()
        with pytest.raises(FileNotFoundError):
            async with storage.open(ms.LOCK_PATH) as f:
                f.read()

    @pytest.mark.asyncio
    async def test_release_skips_others_lock(self, tmp_path):
        storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        svc = MigrateService(config, storage, device_id="owner-b")
        lock = {"owner": "owner-a", "acquired_at": 1, "expires_at": 9999999999}
        await storage.store(ms.LOCK_PATH, json.dumps(lock), overwrite=True)
        await svc.release_lock()  # Should not delete (owned by other)
        async with storage.open(ms.LOCK_PATH) as f:
            assert json.loads(f.read().decode())["owner"] == "owner-a"

    @pytest.mark.asyncio
    async def test_release_missing_lock_noop(self, tmp_path):
        storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        svc = MigrateService(config, storage, device_id="owner-a")
        await svc.release_lock()  # No exception


class TestMetaIdentity:
    """#25: _meta path follows s3_uri + both identity formats compatible read"""

    def _svc_with_vs(self, tmp_path, vs_cfg):
        storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        config._config["vector_store"] = vs_cfg
        return MigrateService(config, storage), storage

    def test_meta_path_follows_s3_uri(self, tmp_path):
        svc, _ = self._svc_with_vs(
            tmp_path,
            {
                "provider": "lancedb_s3",
                "lancedb_s3": {"s3_uri": "s3://bucket/vectors-f10-src/"},
            },
        )
        assert svc._meta_path() == "vectors-f10-src/_meta.json"

    def test_meta_path_default_for_vector_bucket(self, tmp_path):
        svc, _ = self._svc_with_vs(
            tmp_path,
            {
                "provider": "mobilecloud",
                "mobilecloud": {"vector_bucket_name": "b"},
            },
        )
        assert svc._meta_path() == "vectors/_meta.json"

    def test_meta_path_root_prefix(self, tmp_path):
        svc, _ = self._svc_with_vs(
            tmp_path,
            {
                "provider": "lancedb_s3",
                "lancedb_s3": {"s3_uri": "s3://bucket"},
            },
        )
        assert svc._meta_path() == "_meta.json"

    def test_recorded_identity_top_level_format(self, tmp_path):
        """lancedb_s3 _sync_embedder_meta writes top-level format also readable (skip branch can match)"""
        svc, _ = self._svc_with_vs(tmp_path, {"provider": "lancedb_s3", "lancedb_s3": {}})
        meta = {"embedder_model": "intfloat/multilingual-e5-large", "embedding_dims": 1024}
        rec = svc._recorded_identity(meta, "lancedb_s3")
        assert rec["embedder_model"] == "intfloat/multilingual-e5-large"

    def test_recorded_identity_nested_preferred(self, tmp_path):
        """backends nested (fresher) preferred over top-level"""
        svc, _ = self._svc_with_vs(tmp_path, {"provider": "lancedb_s3", "lancedb_s3": {}})
        meta = {
            "embedder_model": "old-model",
            "embedding_dims": 1024,
            "backends": {"lancedb_s3": {"embedder_model": "new-model", "embedding_dims": 1024}},
        }
        rec = svc._recorded_identity(meta, "lancedb_s3")
        assert rec["embedder_model"] == "new-model"

    @pytest.mark.asyncio
    async def test_reembed_writes_to_s3_uri_meta_path(self, tmp_path, monkeypatch):
        """Re-embed writes to _meta.json under s3_uri prefix, not hardcoded vectors/"""
        storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        config._config["vector_store"] = {
            "provider": "lancedb_s3",
            "lancedb_s3": {"s3_uri": "s3://bucket/custom-prefix/"},
        }
        svc = MigrateService(config, storage)
        monkeypatch.setattr(svc, "_identity", lambda: {"embedder_model": "m", "embedding_dims": 4})
        backend = FakeBackend([{"id": "a", "vector": [0.0] * 4, "payload": {"data": "文本"}}])
        monkeypatch.setattr(ms, "build_provider", lambda p, cfg: backend)
        monkeypatch.setattr(
            "mem0.utils.factory.EmbedderFactory.create",
            lambda provider_name, config, vector_config: FakeEmbedder(),
        )
        out = await svc.reembed(write=True)
        assert out["updated"] == 1
        # Written under custom-prefix
        async with storage.open("custom-prefix/_meta.json") as f:
            meta = json.loads(f.read().decode())
        assert meta["backends"]["lancedb_s3"]["embedder_model"] == "m"
        assert meta["embedder_model"] == "m"  # Top-level sync (lancedb_s3 startup check won't false alarm)
        # Hardcoded vectors/_meta.json not created
        with pytest.raises(FileNotFoundError):
            async with storage.open("vectors/_meta.json") as f:
                f.read()


class TestCliTargetCfg:
    """#24: CLI _target_cfg supports lancedb_s3 targets (s3_uri + credentials inherit from storage.s3)"""

    def _config(self):
        from agentstore.llm_client import AgentStoreConfig

        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        config._config["storage"] = {
            "backend": "s3",
            "s3": {
                "endpoint_url": "http://minio:9000",
                "region": "us-east-1",
                "access_key": "ak",
                "secret_key": "sk",
                "bucket": "b",
            },
        }
        return config

    def test_lancedb_s3_cfg_inherits_storage(self):
        from agentstore_cli.commands.migrate import _target_cfg

        cfg = _target_cfg(
            "lancedb_s3", None, "mem0", None, None, 1024, "cosine", s3_uri="s3://b/dst/", config=self._config()
        )
        assert cfg["s3_uri"] == "s3://b/dst/"
        assert cfg["endpoint_url"] == "http://minio:9000"
        assert cfg["access_key"] == "ak"
        assert "vector_bucket_name" not in cfg  # No longer passing vector bucket key incorrectly

    def test_lancedb_s3_cfg_endpoint_override(self):
        from agentstore_cli.commands.migrate import _target_cfg

        cfg = _target_cfg(
            "lancedb_s3",
            None,
            "mem0",
            "http://other:9000",
            "cn-north-1",
            1024,
            "cosine",
            s3_uri="s3://b/dst/",
            config=self._config(),
        )
        assert cfg["endpoint_url"] == "http://other:9000"
        assert cfg["region_name"] == "cn-north-1"

    def test_vector_bucket_cfg_unchanged(self):
        from agentstore_cli.commands.migrate import _target_cfg

        cfg = _target_cfg("mobilecloud", "my-bucket", "mem0", None, None, 1024, "cosine")
        assert cfg["vector_bucket_name"] == "my-bucket"
        assert "s3_uri" not in cfg


class TestCliClear:
    """#30: migrate clear ops command — clear lock/tombstone"""

    def _runner_env(self, tmp_path, monkeypatch):
        from typer.testing import CliRunner

        config = AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"])
        config._config["storage"] = {"backend": "local", "path": str(tmp_path)}
        import agentstore_cli.commands.migrate as cli_migrate

        monkeypatch.setattr(
            cli_migrate, "_load", lambda: (config, get_file_storage(backend="local", storage_path=str(tmp_path)))
        )
        return CliRunner()

    def test_clear_requires_flag(self, tmp_path, monkeypatch):
        from agentstore_cli.commands.migrate import app as migrate_app

        runner = self._runner_env(tmp_path, monkeypatch)
        result = runner.invoke(migrate_app, ["clear"])
        assert result.exit_code == 1
        assert "Specify" in result.output

    def test_clear_lock_and_tombstone(self, tmp_path, monkeypatch):
        from agentstore_cli.commands.migrate import app as migrate_app

        runner = self._runner_env(tmp_path, monkeypatch)
        storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        import asyncio

        async def _seed():
            await storage.store(ms.LOCK_PATH, "{}", overwrite=True)
            await storage.store(ms.TOMBSTONE_PATH, "{}", overwrite=True)

        asyncio.run(_seed())
        result = runner.invoke(migrate_app, ["clear", "--lock", "--tombstone", "--yes"])
        assert result.exit_code == 0
        assert "Cleared" in result.output

        async def _check():
            for p in (ms.LOCK_PATH, ms.TOMBSTONE_PATH):
                assert not await storage.file_exists(p)

        asyncio.run(_check())

    def test_clear_nonexistent_ok(self, tmp_path, monkeypatch):
        from agentstore_cli.commands.migrate import app as migrate_app

        runner = self._runner_env(tmp_path, monkeypatch)
        result = runner.invoke(migrate_app, ["clear", "--lock", "--yes"])
        assert result.exit_code == 0
        assert "no need to clear" in result.output
