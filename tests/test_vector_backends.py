"""Vector bucket backend tests (p7): capability boundary checks + embedder identity guard + three-provider contract consistency (mock)

- capabilities: unknown backend / unsupported metric / dimension exceed / MobileCloud topK warning
- identity guard: first write record / match pass / lancedb mismatch warning / vector bucket mismatch startup fail
- contract consistency: MobileCloud (mock boto3) and Aliyun (mock httpx) same operations produce
  consistent OutputData; signature header contains OSS4-HMAC-SHA256
- All mock layer, no network, zero LLM
"""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.vector_stores.aliyun_oss_vector import AliyunOSSVectors
from agentstore.vector_stores.capabilities import PROVIDER_CAPABILITIES, validate_provider_config
from agentstore.vector_stores.mobilecloud import MobileCloudVectors


class TestCapabilities:
    def test_unknown_provider_rejected(self):
        with pytest.raises(ValueError, match="Unknown vector backend"):
            validate_provider_config("neo4j", {}, 1024)

    def test_unsupported_metric_rejected(self):
        with pytest.raises(ValueError, match="does not support distance metric"):
            validate_provider_config("aliyun_oss_vectors", {"distance_metric": "dot_product"}, 1024)

    def test_dims_overflow_rejected(self):
        with pytest.raises(ValueError, match="exceed backend"):
            validate_provider_config("mobilecloud", {}, 8192)

    def test_mobilecloud_topk_warns(self, caplog):
        import logging

        with caplog.at_level(logging.WARNING):
            validate_provider_config("mobilecloud", {"distance_metric": "cosine"}, 2560)
        assert "topK cap is only 30" in caplog.text

    def test_all_providers_ok(self):
        for p, caps in PROVIDER_CAPABILITIES.items():
            metric = sorted(caps["distance_metrics"])[0]
            validate_provider_config(p, {"distance_metric": metric}, 1024)


class TestEmbedderIdentity:
    """Service-layer identity guard (without init full, directly tests _sync_embedder_identity)"""

    def _svc(self, tmp_path):
        from agentstore.storage.factory import get_file_storage

        svc = MemoryService(AgentStoreConfig(os.environ["AGENTSTORE_CONFIG"]))
        svc._storage = get_file_storage(backend="local", storage_path=str(tmp_path))
        return svc

    def _cfg(self, model="gte-large", dims=1024):
        return {"vector_store": {"config": {"embedding_model_dims": dims}}, "embedder": {"config": {"model": model}}}

    @pytest.mark.asyncio
    async def test_first_write_records(self, tmp_path):
        svc = self._svc(tmp_path)
        await svc._sync_embedder_identity("mobilecloud", self._cfg())
        meta = json.loads((tmp_path / "vectors" / "_meta.json").read_text())
        assert meta["backends"]["mobilecloud"]["embedder_model"] == "gte-large"

    @pytest.mark.asyncio
    async def test_match_passes(self, tmp_path):
        svc = self._svc(tmp_path)
        await svc._sync_embedder_identity("mobilecloud", self._cfg())
        await svc._sync_embedder_identity("mobilecloud", self._cfg())  # no raise means pass

    @pytest.mark.asyncio
    async def test_mismatch_bucket_raises(self, tmp_path):
        svc = self._svc(tmp_path)
        await svc._sync_embedder_identity("mobilecloud", self._cfg())
        with pytest.raises(ValueError, match="Embedder identity mismatch"):
            await svc._sync_embedder_identity("mobilecloud", self._cfg(model="bge-m3", dims=1024))

    @pytest.mark.asyncio
    async def test_mismatch_lancedb_warns_only(self, tmp_path, caplog):
        import logging

        svc = self._svc(tmp_path)
        await svc._sync_embedder_identity("lancedb_s3", self._cfg())
        with caplog.at_level(logging.WARNING):
            await svc._sync_embedder_identity("lancedb_s3", self._cfg(dims=2560))
        assert "Embedder identity mismatch" in caplog.text  # warning, no raise

    @pytest.mark.asyncio
    async def test_switch_backend_no_conflict(self, tmp_path):
        svc = self._svc(tmp_path)
        await svc._sync_embedder_identity("lancedb_s3", self._cfg(dims=1024))
        # switch backend with different embedder: different provider key, no conflict
        await svc._sync_embedder_identity("mobilecloud", self._cfg(dims=2560))


# ---------------------------------------------------------------------------
# Contract consistency (mock transport layer)
# ---------------------------------------------------------------------------


def _mock_mobilecloud():
    """mock boto3 client to construct MobileCloud provider (skip bucket/index network calls)"""
    with patch("boto3.client") as mc:
        client = MagicMock()
        client.get_vector_bucket.return_value = {}
        client.get_index.return_value = {}
        mc.return_value = client
        with patch.object(MobileCloudVectors, "_ensure_bucket_exists"), patch.object(MobileCloudVectors, "create_col"):
            p = MobileCloudVectors(vector_bucket_name="test-bucket", embedding_model_dims=4)
    p.client = client
    return p, client


def _mock_aliyun():
    """mock httpx client to construct Aliyun provider"""
    with patch.object(AliyunOSSVectors, "_ensure_index"):
        p = AliyunOSSVectors(vector_bucket_name="test-bucket", embedding_model_dims=4, access_key="ak", secret_key="sk")
    p._http = MagicMock()
    return p


def _resp(payload: dict):
    r = MagicMock()
    r.status_code = 200
    r.content = json.dumps(payload).encode()
    r.json.return_value = payload
    return r


class TestContractConsistency:
    VECTORS = [[0.1, 0.2, 0.3, 0.4]]
    IDS = ["id1"]
    PAYLOADS = [{"type": "episode", "goal": "修 401"}]

    def test_insert_shape(self):
        mc, mc_client = _mock_mobilecloud()
        mc.insert(self.VECTORS, self.PAYLOADS, self.IDS)
        args = mc_client.put_vectors.call_args.kwargs
        assert args["vectors"][0]["key"] == "id1"
        assert args["vectors"][0]["data"]["float32"] == self.VECTORS[0]
        assert args["vectors"][0]["metadata"]["type"] == "episode"

        al = _mock_aliyun()
        al._http.post.return_value = _resp({})
        al.insert(self.VECTORS, self.PAYLOADS, self.IDS)
        body = json.loads(al._http.post.call_args.kwargs["content"])
        assert body["vectors"][0]["key"] == "id1"
        assert body["vectors"][0]["data"]["float32"] == self.VECTORS[0]

    def test_search_output_shape(self):
        fake_vec = [{"key": "id1", "distance": 0.2, "metadata": {"type": "episode"}}]
        mc, mc_client = _mock_mobilecloud()
        mc_client.query_vectors.return_value = {"vectors": fake_vec}
        al = _mock_aliyun()
        al._http.post.return_value = _resp({"vectors": fake_vec})

        for res in (mc.search(None, [0.1, 0.2, 0.3, 0.4], top_k=5), al.search(None, [0.1, 0.2, 0.3, 0.4], top_k=5)):
            assert len(res) == 1
            item = res[0]
            assert item.id == "id1"
            assert item.payload["type"] == "episode"
            assert 0 <= item.score <= 1  # cosine distance 0.2 → score 0.8

    def test_topk_clamp(self):
        mc, mc_client = _mock_mobilecloud()
        mc_client.query_vectors.return_value = {"vectors": []}
        mc.search(None, [0.1] * 4, top_k=100)
        assert mc_client.query_vectors.call_args.kwargs["topK"] == 30  # MobileCloud clamp

        al = _mock_aliyun()
        al._http.post.return_value = _resp({"vectors": []})
        al.search(None, [0.1] * 4, top_k=1000)
        body = json.loads(al._http.post.call_args.kwargs["content"])
        assert body["topK"] == 500  # Aliyun clamp

    def test_metadata_string_downgrade_mobilecloud(self):
        mc, mc_client = _mock_mobilecloud()
        mc.insert(self.VECTORS, [{"importance": 0.9, "verified": True}], self.IDS)
        meta = mc_client.put_vectors.call_args.kwargs["vectors"][0]["metadata"]
        assert meta == {"importance": "0.9", "verified": "True"}  # number/bool→string

    def test_aliyun_signature_headers(self):
        al = _mock_aliyun()
        al._http.post.return_value = _resp({})
        al.list_cols()
        headers = al._http.post.call_args.kwargs["headers"]
        assert headers["Authorization"].startswith("OSS4-HMAC-SHA256 Credential=ak/")
        assert "x-oss-content-sha256" in headers and "x-oss-date" in headers
        url = al._http.post.call_args.args[0]
        assert "/?listIndexes" in url

    def test_aliyun_requires_credentials(self):
        with pytest.raises(ValueError, match="access_key"):
            with patch.object(AliyunOSSVectors, "_ensure_index"):
                AliyunOSSVectors(vector_bucket_name="b")

    def test_metadata_dict_json_serialized(self):
        """#26: dict metadata uses json.dumps (aligned with migrate _canon_payload), not Python repr"""
        mc, mc_client = _mock_mobilecloud()
        mc.insert(self.VECTORS, [{"detail": {"step": 12, "tags": ["f10"]}, "refs": ["a", "b"]}], self.IDS)
        meta = mc_client.put_vectors.call_args.kwargs["vectors"][0]["metadata"]
        assert meta["detail"] == '{"step": 12, "tags": ["f10"]}'  # JSON double-quoted, keys sorted
        assert meta["refs"] == ["a", "b"]  # string array kept as-is (not dumps)

    def test_metadata_dict_roundtrip_matches_canon(self):
        """#26: canonicalized target side matches source _canon_payload comparison (verify no false negatives)"""
        import agentstore.migrate_service as ms

        mc, mc_client = _mock_mobilecloud()
        src_payload = {"data": "x", "detail": {"step": 7, "tags": ["f10", "drill"]}, "score": 0.64, "verified": True}
        mc.insert(self.VECTORS, [src_payload], self.IDS)
        tgt_payload = mc_client.put_vectors.call_args.kwargs["vectors"][0]["metadata"]
        canon_src = ms.MigrateService._canon_payload(src_payload)
        canon_tgt = ms.MigrateService._canon_payload(tgt_payload)
        # target side keys are subset of source (None keys dropped), compare one by one
        assert all(canon_src.get(k) == v for k, v in canon_tgt.items())


class TestCreateColRetry:
    """#27: async deletion window create_index 'already exists'/4002 should retry with backoff"""

    def _mc_for_create(self):
        with patch("boto3.client") as m:
            client = MagicMock()
            m.return_value = client
            with (
                patch.object(MobileCloudVectors, "_ensure_bucket_exists"),
                patch.object(MobileCloudVectors, "create_col"),
            ):
                p = MobileCloudVectors(vector_bucket_name="b", embedding_model_dims=4)
        p.client = client
        return p, client

    def test_already_exists_retried(self):
        from botocore.exceptions import ClientError

        p, client = self._mc_for_create()
        client.get_index.side_effect = ClientError(
            {"Error": {"Code": "1801", "Message": "index not found"}}, "GetIndex"
        )
        err = ClientError(
            {
                "Error": {
                    "Code": "2201",
                    "Message": "vector executor response error, detail=table already exists, errorCode=4002",
                }
            },
            "CreateIndex",
        )
        client.create_index.side_effect = [err, err, {}]  # first two 4002, third succeeds
        with patch("time.sleep"):
            p.create_col("idx", 4, "cosine")
        assert client.create_index.call_count == 3

    def test_persistent_error_raises(self):
        from botocore.exceptions import ClientError

        p, client = self._mc_for_create()
        client.get_index.side_effect = ClientError(
            {"Error": {"Code": "1801", "Message": "index not found"}}, "GetIndex"
        )
        err = ClientError({"Error": {"Code": "500", "Message": "internal error"}}, "CreateIndex")
        client.create_index.side_effect = err
        with patch("time.sleep"), pytest.raises(ClientError):
            p.create_col("idx", 4, "cosine")
        assert client.create_index.call_count == 1  # non-transient error, no retry
