"""Aliyun OSS Vectors vector bucket as a Mem0 VectorStore provider (p7 enterprise)

================================================================================
⚠️ Verification-level disclaimer: this provider is **mock-grade delivery** —
implemented from the notes.md §3.2 research table (PutVectors/QueryVectors
data structures are isomorphic to AWS, REST path POST /?<action>, OSS V4
signing), without a real Aliyun account verification. Fix paths/field names
against official docs before production use.
================================================================================

Differences from AWS/MobileCloud (boto3 s3vectors):
- Plain HTTP REST (no boto3): POST https://<bucket>.<endpoint>/?<action>
- Auth: OSS4-HMAC-SHA256 signature (date-scoped signing chain)
- topK cap 500; full metadata types; richest filter operators of the three
  (including $gt/$lt/$nor); no dot_product distance metric
  (blocked by capabilities.py startup validation)

Mem0 VectorStoreBase mapping: create_col→?createIndex / insert→?putVectors /
search→?queryVectors / delete→?deleteVectors / get→?getVectors /
list_cols→?listIndexes / delete_col→?deleteIndex / list→?listVectors
"""

import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime

from mem0.vector_stores.base import VectorStoreBase
from pydantic import BaseModel

logger = logging.getLogger(__name__)

ALIYUN_MAX_TOP_K = 500
ALIYUN_MAX_PUT_BATCH = 500


class OutputData(BaseModel):
    """Mem0 standard output format: id + score + payload"""

    id: str | None
    score: float | None
    payload: dict | None


class AliyunOSSVectors(VectorStoreBase):
    """Aliyun OSS Vectors Mem0 VectorStore implementation (REST + OSS V4 signing)"""

    def __init__(
        self,
        vector_bucket_name: str,
        collection_name: str = "mem0",
        embedding_model_dims: int = 2560,
        distance_metric: str = "cosine",
        endpoint_url: str = "oss-cn-hangzhou.aliyuncs.com",
        region_name: str = "cn-hangzhou",
        access_key: str | None = None,
        secret_key: str | None = None,
        security_token: str | None = None,
    ):
        if not access_key or not secret_key:
            raise ValueError("Aliyun OSS Vectors requires access_key/secret_key")
        self.bucket = vector_bucket_name
        self.collection_name = collection_name
        self.embedding_model_dims = embedding_model_dims
        self.distance_metric = distance_metric
        self.endpoint = endpoint_url
        self.region = region_name
        self._ak = access_key
        self._sk = secret_key
        self._token = security_token
        self._host = f"https://{self.bucket}.{self.endpoint}"

        import httpx

        self._http = httpx.Client(timeout=60.0)
        self._ensure_index()

    # ------------------------------------------------------------------
    # OSS V4 signing (OSS4-HMAC-SHA256)
    # ------------------------------------------------------------------

    def _sign_headers(self, action: str, body: bytes) -> dict[str, str]:
        """Build request headers with OSS V4 signature (query is only ?<action>, no extra params)"""
        now = datetime.now(UTC)
        date_stamp = now.strftime("%Y%m%d")
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        payload_hash = hashlib.sha256(body).hexdigest()

        headers = {
            "x-oss-date": amz_date,
            "x-oss-content-sha256": payload_hash,
            "content-type": "application/json",
            "host": f"{self.bucket}.{self.endpoint}",
        }
        if self._token:
            headers["x-oss-security-token"] = self._token

        canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in sorted(headers))
        canonical_request = "\n".join(
            [
                "POST",
                "/",
                f"{action}",
                canonical_headers,
                "",
                payload_hash,
            ]
        )
        scope = f"{date_stamp}/{self.region}/oss/aliyun_v4_request"
        string_to_sign = "\n".join(
            [
                "OSS4-HMAC-SHA256",
                amz_date,
                scope,
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ]
        )

        def _hmac(key: bytes, msg: str) -> bytes:
            return hmac.new(key, msg.encode(), hashlib.sha256).digest()

        k1 = _hmac(f"aliyun_v4{self._sk}".encode(), date_stamp)
        k2 = _hmac(k1, self.region)
        k3 = _hmac(k2, "oss")
        k4 = _hmac(k3, "aliyun_v4_request")
        signature = hmac.new(k4, string_to_sign.encode(), hashlib.sha256).hexdigest()

        headers["Authorization"] = f"OSS4-HMAC-SHA256 Credential={self._ak}/{scope},Signature={signature}"
        return headers

    def _request(self, action: str, payload: dict) -> dict:
        """Signed POST /?<action>, returns response JSON; 4xx/5xx raise with status code"""
        body = json.dumps(payload).encode()
        resp = self._http.post(f"{self._host}/?{action}", content=body, headers=self._sign_headers(action, body))
        if resp.status_code >= 400:
            raise RuntimeError(f"OSS Vectors {action} HTTP {resp.status_code}: {resp.text[:200]}")
        return resp.json() if resp.content else {}

    # ------------------------------------------------------------------
    # Format conversion
    # ------------------------------------------------------------------

    def _distance_to_score(self, raw: float | None) -> float | None:
        if raw is None:
            return None
        if self.distance_metric == "euclidean":
            return 1.0 / (1.0 + raw)
        return max(0.0, 1.0 - raw)  # cosine

    def _parse_output(self, vectors: list[dict]) -> list[OutputData]:
        out = []
        for v in vectors:
            payload = v.get("metadata", {})
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except json.JSONDecodeError:
                    payload = {}
            out.append(OutputData(id=v.get("key"), score=self._distance_to_score(v.get("distance")), payload=payload))
        return out

    def _convert_filters(self, filters: dict | None) -> dict | None:
        """Mem0 filters → Aliyun filter syntax (richest of the three vendors, all operators pass through)"""
        return filters or None

    # ------------------------------------------------------------------
    # VectorStoreBase implementation
    # ------------------------------------------------------------------

    def _ensure_index(self):
        self.create_col(self.collection_name, self.embedding_model_dims, self.distance_metric)

    def create_col(self, name, vector_size, distance):
        self._request(
            "createIndex",
            {
                "indexName": name,
                "dataType": "float32",
                "dimension": vector_size,
                "distanceMetric": distance,
            },
        )

    def insert(self, vectors, payloads=None, ids=None):
        all_vectors = [
            {
                "key": ids[i],
                "data": {"float32": vec},
                "metadata": payloads[i] if payloads else {},
            }
            for i, vec in enumerate(vectors)
        ]
        for start in range(0, len(all_vectors), ALIYUN_MAX_PUT_BATCH):
            self._request(
                "putVectors",
                {
                    "indexName": self.collection_name,
                    "vectors": all_vectors[start : start + ALIYUN_MAX_PUT_BATCH],
                },
            )

    def search(self, query, vectors, top_k=5, filters=None):
        effective = min(top_k, ALIYUN_MAX_TOP_K)
        if top_k > ALIYUN_MAX_TOP_K:
            logger.debug(f"topK {top_k} exceeds Aliyun cap, truncated to {ALIYUN_MAX_TOP_K}")
        payload = {
            "indexName": self.collection_name,
            "queryVector": {"float32": vectors},
            "topK": effective,
            "returnDistance": True,
            "returnMetadata": True,
        }
        if f := self._convert_filters(filters):
            payload["filter"] = f
        return self._parse_output(self._request("queryVectors", payload).get("vectors", []))

    def delete(self, vector_id):
        self._request("deleteVectors", {"indexName": self.collection_name, "keys": [vector_id]})

    def update(self, vector_id, vector=None, payload=None):
        if vector is None:
            existing = self.get(vector_id)
            if existing is None:
                return
            got = self._request(
                "getVectors",
                {"indexName": self.collection_name, "keys": [vector_id], "returnData": True, "returnMetadata": True},
            )
            vecs = got.get("vectors", [])
            if not vecs:
                return
            vector = vecs[0].get("data", {}).get("float32")
            if vector is None:
                return
            if payload is None:
                payload = existing.payload
        self.insert([vector], [payload], [vector_id])

    def get(self, vector_id) -> OutputData | None:
        got = self._request(
            "getVectors",
            {"indexName": self.collection_name, "keys": [vector_id], "returnData": False, "returnMetadata": True},
        )
        vecs = got.get("vectors", [])
        return self._parse_output(vecs)[0] if vecs else None

    def list_cols(self):
        resp = self._request("listIndexes", {})
        return [i["indexName"] for i in resp.get("indexes", [])]

    def delete_col(self):
        self._request("deleteIndex", {"indexName": self.collection_name})

    def col_info(self):
        return self._request("getIndex", {"indexName": self.collection_name}).get("index", {})

    def list(self, filters=None, top_k=None):
        all_vectors, token = [], None
        while True:
            payload = {
                "indexName": self.collection_name,
                "returnData": False,
                "returnMetadata": True,
                "maxResults": 1000,
            }
            if token:
                payload["nextToken"] = token
            resp = self._request("listVectors", payload)
            all_vectors.extend(resp.get("vectors", []))
            token = resp.get("nextToken")
            if not token:
                break
        results = self._parse_output(all_vectors)
        if filters:
            results = [r for r in results if r.payload and all(r.payload.get(k) == v for k, v in filters.items())]
        if top_k:
            results = results[:top_k]
        return [results]

    def reset(self):
        self.delete_col()
        import time

        time.sleep(2)
        self.create_col(self.collection_name, self.embedding_model_dims, self.distance_metric)


def register_aliyun():
    """Runtime-register the aliyun_oss_vectors provider into Mem0 (same mechanism as mobilecloud)"""
    import sys
    from types import ModuleType

    from mem0.utils.factory import VectorStoreFactory
    from mem0.vector_stores.configs import VectorStoreConfig
    from pydantic import BaseModel as PydanticBaseModel
    from pydantic import Field

    class AliyunOSSVectorsConfig(PydanticBaseModel):
        vector_bucket_name: str = Field(description="Aliyun OSS vector bucket name")
        collection_name: str = Field("mem0", description="vector index name")
        embedding_model_dims: int = Field(2560, description="vector dimensions")
        distance_metric: str = Field("cosine", description="distance metric (no dot_product)")
        endpoint_url: str = Field("oss-cn-hangzhou.aliyuncs.com", description="OSS endpoint")
        region_name: str = Field("cn-hangzhou", description="region")
        access_key: str | None = Field(None, description="Aliyun access key")
        secret_key: str | None = Field(None, description="Aliyun secret key")
        security_token: str | None = Field(None, description="STS token (optional)")

        model_config = {"arbitrary_types_allowed": True}

    config_module = ModuleType("mem0.configs.vector_stores.aliyun_oss_vectors")
    config_module.AliyunOSSVectorsConfig = AliyunOSSVectorsConfig
    sys.modules["mem0.configs.vector_stores.aliyun_oss_vectors"] = config_module

    VectorStoreConfig._provider_configs.default["aliyun_oss_vectors"] = "AliyunOSSVectorsConfig"
    VectorStoreFactory.provider_to_class["aliyun_oss_vectors"] = (
        "agentstore.vector_stores.aliyun_oss_vector.AliyunOSSVectors"
    )

    logger.info("✅ aliyun_oss_vectors provider registered into Mem0")
    return AliyunOSSVectorsConfig
