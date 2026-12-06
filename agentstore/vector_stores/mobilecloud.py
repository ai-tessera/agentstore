"""MobileCloud vector bucket as a Mem0 VectorStore provider

================================================================================
Design overview
================================================================================

This module implements Mem0's `VectorStoreBase` interface, plugging the
MobileCloud EOS vector bucket into the Mem0 memory engine: vector memories
refined by `Memory.add()` are written directly to the bucket, and
`Memory.search()` performs semantic retrieval against it.

[Mapping to MobileCloud vector bucket API]
  Mem0 VectorStoreBase       MobileCloud vector bucket API
  ─────────────────────────────────────────────────────
  create_col()          →    create_index()
  insert()              →    put_vectors()
  search()              →    query_vectors()
  delete()              →    delete_vectors()
  update()              →    get_vectors() + put_vectors() (overwrite)
  get()                 →    get_vectors()
  list_cols()           →    list_indexes()
  delete_col()          →    delete_index()
  col_info()            →    get_index()
  list()                →    list_vectors()
  reset()               →    delete_index() + create_index()

[Adapting to MobileCloud limits]
  - topK capped at 30: search() auto-truncates to min(top_k, 30)
  - Metadata supports only string / string array: insert() auto-converts
    number/bool to string
  - Filter operators limited to $eq/$ne/$in/$nin/$exists/$and/$or:
    search() silently drops unsupported $gt/$gte/$lt/$lte/$nor
  - Distance metrics cosine/euclidean/dot_product — all supported

[Registration]
  This module is not a built-in Mem0 provider but an AgentStore custom
  provider, plugged into Mem0 via runtime registration (see
  register_mobilecloud()).
================================================================================
"""

import json
import logging
import time

import boto3
from botocore.exceptions import ClientError
from mem0.vector_stores.base import VectorStoreBase
from pydantic import BaseModel

logger = logging.getLogger(__name__)

# MobileCloud vector bucket limits (Phase 0/7 measurements)
MOBILECLOUD_MAX_TOP_K = 30
MOBILECLOUD_MAX_PUT_BATCH = 500
MOBILECLOUD_MAX_GET_BATCH = 100
MOBILECLOUD_MAX_DELETE_BATCH = 500
MOBILECLOUD_MAX_METADATA_KEYS = 10  # p7 measured 2207: metadata keys per vector ≤10
MOBILECLOUD_MAX_METADATA_BYTES = 2000  # p7 measured 2208: filterable metadata ≤2048B (headroom kept)

# Priority keys kept when key count exceeds the limit (filterable/lineage primary keys);
# the rest is packed into an _extra JSON string
_PRIORITY_META_KEYS = (
    "type",
    "goal",
    "outcome",
    "lesson",
    "scene",
    "session_id",
    "status",
    "polarity",
    "topic",
    "occurred_at",
)
# Long-text fields truncatable within the byte budget
# (full text lives in the vector text and refs originals; payload truncation loses nothing)
_TRUNCATABLE_KEYS = ("goal", "outcome", "lesson", "current_step", "blocker")


class OutputData(BaseModel):
    """Mem0 standard output format: id + score + payload"""

    id: str | None
    score: float | None
    payload: dict | None


class MobileCloudVectors(VectorStoreBase):
    """MobileCloud vector bucket Mem0 VectorStore implementation

    Args:
        vector_bucket_name: vector bucket name
        collection_name: index name (Mem0 collection ≈ index in a vector bucket)
        embedding_model_dims: vector dimensions (must match the embedding model output)
        distance_metric: distance metric (cosine / euclidean / dot_product)
        endpoint_url: MobileCloud vector bucket service endpoint
        region_name: region
        access_key: MobileCloud access key
        secret_key: MobileCloud secret key
    """

    def __init__(
        self,
        vector_bucket_name: str,
        collection_name: str = "mem0",
        embedding_model_dims: int = 2560,
        distance_metric: str = "cosine",
        endpoint_url: str = "http://eos-vectors.jinan.cmecloud.cn",
        region_name: str = "jinan1",
        access_key: str | None = None,
        secret_key: str | None = None,
    ):
        from botocore.config import Config

        self.client = boto3.client(
            "s3vectors",
            endpoint_url=endpoint_url,
            region_name=region_name,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            # Same stale keep-alive rationale as S3FileStorage: fail fast on a
            # silently dead idle connection instead of stalling past the CLI timeout.
            config=Config(connect_timeout=10, read_timeout=15),
        )
        self.vector_bucket_name = vector_bucket_name
        self.collection_name = collection_name
        self.embedding_model_dims = embedding_model_dims
        self.distance_metric = distance_metric

        self._ensure_bucket_exists()
        self.create_col(self.collection_name, self.embedding_model_dims, self.distance_metric)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_not_found(e: ClientError) -> bool:
        """Check whether a ClientError means "resource does not exist"

        MobileCloud vector bucket error code formats differ from AWS:
        - Bucket missing: error code 1502, message contains "bucket not found"
        - Index missing: error code 404, or contains "NoSuchVectorIndex" / "not found"
        Match loosely to stay compatible with multiple error formats.
        """
        err_str = str(e).lower()
        code = e.response.get("Error", {}).get("Code", "")
        return (
            "notfound" in err_str.replace(" ", "")
            or "not found" in err_str
            or "nosuch" in err_str.replace("_", "").replace("-", "")
            or code in ("NotFoundException", "NoSuchBucket", "NoSuchVectorIndex", "404", "1502")
        )

    def _ensure_bucket_exists(self):
        """Ensure the vector bucket exists, create if missing"""
        try:
            self.client.get_vector_bucket(vectorBucketName=self.vector_bucket_name)
            logger.info(f"Vector bucket '{self.vector_bucket_name}' already exists")
        except ClientError as e:
            if self._is_not_found(e):
                logger.info(f"Vector bucket '{self.vector_bucket_name}' does not exist, creating")
                self.client.create_vector_bucket(vectorBucketName=self.vector_bucket_name)
            else:
                raise

    @staticmethod
    def _normalize_metadata(metadata: dict | None) -> dict:
        """Metadata normalization: MobileCloud supports only string / string array, keys ≤10

        - number/bool/None → string (None dropped)
        - Key-count overflow: priority keys stay as standalone filterable
          fields, the rest is packed into an `_extra` JSON string
          (parseable on get/list read-back, but not filterable)
        """
        if not metadata:
            return {}
        normalized = {}
        for k, v in metadata.items():
            if v is None:
                continue
            if isinstance(v, str):
                normalized[k] = v
            elif isinstance(v, (list, tuple)):
                normalized[k] = [str(item) for item in v]
            elif isinstance(v, dict):
                # dict → JSON string (aligned with migrate_service._canon_payload's
                # json.dumps serialization, so migration verification compares by
                # content instead of false-positive Python repr diffs)
                normalized[k] = json.dumps(v, ensure_ascii=False, sort_keys=True)
            else:
                # number / bool / other types → string
                normalized[k] = str(v)
        if len(normalized) > MOBILECLOUD_MAX_METADATA_KEYS:
            keep = {k: normalized[k] for k in _PRIORITY_META_KEYS if k in normalized}
            room = MOBILECLOUD_MAX_METADATA_KEYS - len(keep) - 1  # reserve 1 slot for _extra
            if room > 0:  # fewer than 9 priority keys: fill remaining slots in original order
                for k in normalized:
                    if k not in keep and room > 0:
                        keep[k] = normalized[k]
                        room -= 1
            extra = {k: v for k, v in normalized.items() if k not in keep}
            keep["_extra"] = json.dumps(extra, ensure_ascii=False)
            normalized = keep
        # Byte hard cap (measured 2208): single-pass deterministic degradation (no loop, no livelock)
        # Full text still lives in the vector text/refs originals; payload truncation loses nothing
        size = len(json.dumps(normalized, ensure_ascii=False).encode("utf-8"))
        if size > MOBILECLOUD_MAX_METADATA_BYTES:
            normalized["_truncated"] = "true"
            for key in _TRUNCATABLE_KEYS:  # truncate long-text fields to 50 chars minimum
                if key in normalized and len(str(normalized[key])) > 50:
                    v = normalized[key]
                    if isinstance(v, list):
                        v = json.dumps(v, ensure_ascii=False)
                    normalized[key] = str(v)[:50] + "…"
            size = len(json.dumps(normalized, ensure_ascii=False).encode("utf-8"))
        if size > MOBILECLOUD_MAX_METADATA_BYTES and "_extra" in normalized:
            normalized["_extra"] = normalized["_extra"][:800]  # halve the big-field pack
            size = len(json.dumps(normalized, ensure_ascii=False).encode("utf-8"))
        if size > MOBILECLOUD_MAX_METADATA_BYTES:
            # Final fallback: keep only filterable primary keys + marker (all structured
            # payload fields sacrificed; content still recoverable from vector text/refs)
            marker = {k: normalized[k] for k in ("_truncated",) if k in normalized}
            keep = {k: normalized[k] for k in _PRIORITY_META_KEYS if k in normalized and len(str(normalized[k])) <= 200}
            normalized = {**keep, **marker}
        return normalized

    def _distance_to_score(self, raw_distance: float | None) -> float | None:
        """Convert distance to similarity score (Mem0 expects higher = more similar, [0,1])

        - cosine distance range [0, 2]: score = max(0, 1 - distance)
        - euclidean distance unbounded: score = 1 / (1 + distance)
        - dot_product: used as-is (larger = more similar)
        """
        if raw_distance is None:
            return None
        if self.distance_metric == "euclidean":
            return 1.0 / (1.0 + raw_distance)
        if self.distance_metric == "dot_product":
            return raw_distance
        return max(0.0, 1.0 - raw_distance)

    def _parse_output(self, vectors: list[dict]) -> list[OutputData]:
        """Convert MobileCloud response format to Mem0's OutputData format"""
        results = []
        for v in vectors:
            payload = v.get("metadata", {})
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except json.JSONDecodeError:
                    payload = {}
            score = self._distance_to_score(v.get("distance"))
            results.append(OutputData(id=v.get("key"), score=score, payload=payload))
        return results

    def _convert_filters(self, filters: dict | None) -> dict | None:
        """Convert Mem0 filters to MobileCloud-supported filter syntax

        MobileCloud supports: $eq/$ne/$in/$nin/$exists/$and/$or
        Unsupported: $gt/$gte/$lt/$lte/$nor → degraded away (not filtered client-side either)
        """
        if not filters:
            return None
        # POC stage: only $eq and top-level key=value direct mapping supported
        # Complex filters (AND/OR/NOT) come in a later version
        converted = {}
        for k, v in filters.items():
            if isinstance(v, dict):
                # Already operator form: keep supported operators
                supported = {op: val for op, val in v.items() if op in ("$eq", "$ne", "$in", "$nin", "$exists")}
                if supported:
                    converted[k] = supported
            else:
                # Top-level key=value → treated as $eq
                converted[k] = v if isinstance(v, str) else str(v)
        return converted if converted else None

    # ------------------------------------------------------------------
    # VectorStoreBase abstract method implementations
    # ------------------------------------------------------------------

    def create_col(self, name, vector_size, distance):
        """Create a vector index (Mem0 collection ≈ vector bucket index)

        When the index already exists, verify dims/metric — an existing index
        with mismatched dims would only blow up at put time (2204 vector
        dimension mismatch); failing at startup is far clearer.
        """
        try:
            info = self.client.get_index(vectorBucketName=self.vector_bucket_name, indexName=name)
            existing = info.get("index", {})
            exist_dims = existing.get("dimension")
            exist_metric = existing.get("distanceMetric")
            if exist_dims is not None and int(exist_dims) != int(vector_size):
                raise ValueError(
                    f"Index '{name}' already exists with mismatched dims: existing {exist_dims} vs "
                    f"configured {vector_size} — pick a different index name or drop the old index and rebuild"
                )
            if exist_metric and exist_metric != distance:
                raise ValueError(f"Index '{name}' already exists with mismatched metric: {exist_metric} vs {distance}")
            logger.info(f"Index '{name}' already exists (dims/metric match)")
        except ClientError as e:
            if self._is_not_found(e):
                # Same-name index deletion is async (table is dropping / already exists 4002);
                # immediate recreate hits 2201/4002 — backoff retry
                for attempt in range(5):
                    try:
                        self.client.create_index(
                            vectorBucketName=self.vector_bucket_name,
                            indexName=name,
                            dataType="float32",
                            dimension=vector_size,
                            distanceMetric=distance,
                        )
                        break
                    except ClientError as ce:
                        msg = str(ce).lower()
                        transient = "dropping" in msg or "already exists" in msg or "4002" in msg
                        if transient and attempt < 4:
                            time.sleep(2 * (attempt + 1))
                            continue
                        raise
                logger.info(f"Index '{name}' created (dimension={vector_size})")
            else:
                raise

    def insert(self, vectors, payloads=None, ids=None):
        """Batch-write vectors (max 500 per call, auto-batched beyond that)"""
        all_vectors = []
        for i, vec in enumerate(vectors):
            all_vectors.append(
                {
                    "key": ids[i],
                    "data": {"float32": vec},
                    "metadata": self._normalize_metadata(payloads[i] if payloads else {}),
                }
            )

        for batch_start in range(0, len(all_vectors), MOBILECLOUD_MAX_PUT_BATCH):
            batch = all_vectors[batch_start : batch_start + MOBILECLOUD_MAX_PUT_BATCH]
            self.client.put_vectors(
                vectorBucketName=self.vector_bucket_name,
                indexName=self.collection_name,
                vectors=batch,
            )

    def search(self, query, vectors, top_k=5, filters=None):
        """Similarity search (topK auto-truncated to MobileCloud's cap of 30)"""
        effective_top_k = min(top_k, MOBILECLOUD_MAX_TOP_K)
        if top_k > MOBILECLOUD_MAX_TOP_K:
            logger.debug(f"topK {top_k} exceeds MobileCloud cap, truncated to {MOBILECLOUD_MAX_TOP_K}")

        params = {
            "vectorBucketName": self.vector_bucket_name,
            "indexName": self.collection_name,
            "queryVector": {"float32": vectors},
            "topK": effective_top_k,
            "returnDistance": True,
            "returnMetadata": True,
        }
        converted_filters = self._convert_filters(filters)
        if converted_filters:
            params["filter"] = converted_filters

        response = self.client.query_vectors(**params)
        return self._parse_output(response.get("vectors", []))

    def delete(self, vector_id):
        """Delete a single vector by key"""
        self.client.delete_vectors(
            vectorBucketName=self.vector_bucket_name,
            indexName=self.collection_name,
            keys=[vector_id],
        )

    def update(self, vector_id, vector=None, payload=None):
        """Update a vector (MobileCloud put_vectors overwrites the same key entirely)

        When vector=None (metadata-only update), read the existing vector
        first, then overwrite with it.
        """
        if vector is None:
            existing = self.get(vector_id)
            if existing is None:
                logger.warning(f"update: {vector_id} does not exist, skipping")
                return
            response = self.client.get_vectors(
                vectorBucketName=self.vector_bucket_name,
                indexName=self.collection_name,
                keys=[vector_id],
                returnData=True,
                returnMetadata=True,
            )
            vecs = response.get("vectors", [])
            if not vecs:
                return
            vector = vecs[0].get("data", {}).get("float32")
            if vector is None:
                return
            if payload is None:
                payload = existing.payload
        self.insert(vectors=[vector], payloads=[payload], ids=[vector_id])

    def get(self, vector_id) -> OutputData | None:
        """Read a single vector by key (metadata included, vector data excluded)"""
        response = self.client.get_vectors(
            vectorBucketName=self.vector_bucket_name,
            indexName=self.collection_name,
            keys=[vector_id],
            returnData=False,
            returnMetadata=True,
        )
        vectors = response.get("vectors", [])
        if not vectors:
            return None
        return self._parse_output(vectors)[0]

    def list_cols(self):
        """List all indexes under the current bucket"""
        response = self.client.list_indexes(vectorBucketName=self.vector_bucket_name)
        return [idx["indexName"] for idx in response.get("indexes", [])]

    def delete_col(self):
        """Delete the index (including all vector data)"""
        self.client.delete_index(vectorBucketName=self.vector_bucket_name, indexName=self.collection_name)

    def col_info(self):
        """Get index metadata"""
        response = self.client.get_index(vectorBucketName=self.vector_bucket_name, indexName=self.collection_name)
        return response.get("index", {})

    def list(self, filters=None, top_k=None):
        """List all vectors (paginated scan)"""
        all_vectors = []
        next_token = None
        while True:
            params = {
                "vectorBucketName": self.vector_bucket_name,
                "indexName": self.collection_name,
                "returnData": False,
                "returnMetadata": True,
                "maxResults": 1000,
            }
            if next_token:
                params["nextToken"] = next_token
            response = self.client.list_vectors(**params)
            all_vectors.extend(response.get("vectors", []))
            next_token = response.get("nextToken")
            if not next_token:
                break

        results = self._parse_output(all_vectors)
        if filters:
            results = [r for r in results if r.payload and all(r.payload.get(k) == v for k, v in filters.items())]
        if top_k:
            results = results[:top_k]
        return [results]

    def reset(self):
        """Reset: delete the index and recreate it"""
        logger.warning(f"Resetting index {self.collection_name}")
        self.delete_col()
        # Vector bucket index recreation after deletion requires a wait
        time.sleep(2)
        self.create_col(self.collection_name, self.embedding_model_dims, self.distance_metric)

    def list_with_vectors(self) -> "list[dict]":
        """List all records including vector data (returnData=True) — migration source read surface (p7)"""
        all_vectors, token = [], None
        while True:
            params = {
                "vectorBucketName": self.vector_bucket_name,
                "indexName": self.collection_name,
                "returnData": True,
                "returnMetadata": True,
                "maxResults": 1000,
            }
            if token:
                params["nextToken"] = token
            resp = self.client.list_vectors(**params)
            all_vectors.extend(resp.get("vectors", []))
            token = resp.get("nextToken")
            if not token:
                break
        return [
            {"id": v.get("key"), "vector": v.get("data", {}).get("float32") or [], "payload": v.get("metadata", {})}
            for v in all_vectors
        ]


# ==============================================================================
# Runtime registration into Mem0
#
# Mem0's VectorStoreConfig and VectorStoreFactory both validate provider
# names; unknown providers are rejected. Runtime registration plugs
# mobilecloud into Mem0 without forking Mem0 code.
# ==============================================================================


def register_mobilecloud():
    """Register the mobilecloud provider into Mem0's VectorStoreConfig and VectorStoreFactory"""
    import sys
    from types import ModuleType

    from mem0.utils.factory import VectorStoreFactory
    from mem0.vector_stores.configs import VectorStoreConfig

    # 1. Create the config class (Pydantic model, structurally aligned with S3VectorsConfig)
    from pydantic import BaseModel as PydanticBaseModel
    from pydantic import Field

    class MobileCloudVectorsConfig(PydanticBaseModel):
        vector_bucket_name: str = Field(description="MobileCloud vector bucket name")
        collection_name: str = Field("mem0", description="vector index name")
        embedding_model_dims: int = Field(2560, description="vector dimensions")
        distance_metric: str = Field("cosine", description="distance metric")
        endpoint_url: str = Field(
            "http://eos-vectors.jinan.cmecloud.cn", description="MobileCloud vector bucket endpoint"
        )
        region_name: str = Field("jinan1", description="region")
        access_key: str | None = Field(None, description="MobileCloud access key")
        secret_key: str | None = Field(None, description="MobileCloud secret key")

        model_config = {"arbitrary_types_allowed": True}

    # 2. Inject the config module into the mem0.configs.vector_stores namespace
    #    (Mem0's validator imports mem0.configs.vector_stores.mobilecloud)
    config_module = ModuleType("mem0.configs.vector_stores.mobilecloud")
    config_module.MobileCloudVectorsConfig = MobileCloudVectorsConfig
    sys.modules["mem0.configs.vector_stores.mobilecloud"] = config_module

    # 3. Register into both registries
    #    Note: VectorStoreConfig._provider_configs is a Pydantic ModelPrivateAttr;
    #    the real dict lives in its .default attribute and must be modified via .default
    VectorStoreConfig._provider_configs.default["mobilecloud"] = "MobileCloudVectorsConfig"
    VectorStoreFactory.provider_to_class["mobilecloud"] = "agentstore.vector_stores.mobilecloud.MobileCloudVectors"

    logger.info("✅ mobilecloud provider registered into Mem0")
    return MobileCloudVectorsConfig
