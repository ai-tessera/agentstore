"""Vector bucket capability declarations + startup validation (p7 enterprise vector bucket abstraction)

The three vector bucket APIs share an isomorphic data plane (PutVectors/QueryVectors
structures match); differences live in capability boundaries (notes.md §3.2 research
table). This module folds the differences into declarative Capabilities and validates
config legality (dims/distance metric) uniformly at service startup. Out-of-bounds
behavior contract:
- topK above cap → clamp inside provider + log (mobilecloud implemented)
- Unsupported metadata types (number/bool) → degrade to string inside provider (mobilecloud implemented)
- Unsupported distance metric → fail at startup (wrong metric = ruined index, irreversible)

Provider selection: AWS uses mem0 built-in s3_vectors directly (topK 10000 / full
metadata types, no custom code needed); mobilecloud/aliyun are custom providers
(runtime-registered).
"""

import logging

logger = logging.getLogger(__name__)

# Per-backend capability boundaries (source: notes.md §3.2 cloud vendor vector bucket comparison table)
PROVIDER_CAPABILITIES: dict[str, dict] = {
    "lancedb_s3": {  # personal-edition default (LanceDB on S3, searchable right after write)
        "topk_limit": None,  # unbounded (embedded full-table scan)
        "metadata_string_only": False,
        "filter_ops": {"$eq"},  # client-side filtering (handled in lancedb_s3.search)
        "distance_metrics": {"cosine", "euclidean", "dot_product"},
        "max_dims": None,
        "vector_bucket": False,
    },
    "s3_vectors": {  # AWS S3 Vectors (mem0 built-in provider)
        "topk_limit": 10_000,
        "metadata_string_only": False,
        "filter_ops": {
            "$eq",
            "$ne",
            "$in",
            "$nin",
            "$exists",
            "$and",
            "$or",
            "$gt",
            "$gte",
            "$lt",
            "$lte",
        },  # JSON document filter
        "distance_metrics": {"cosine", "euclidean"},
        "max_dims": 4096,
        "vector_bucket": True,
    },
    "mobilecloud": {  # MobileCloud EOS vector bucket (custom, p0-s10 verified on real infra)
        "topk_limit": 30,
        "metadata_string_only": True,  # number/bool degraded to string
        "metadata_max_keys": 10,  # p7 measured 2207: overflow auto-packed into _extra
        "filter_ops": {"$eq", "$ne", "$in", "$nin", "$exists", "$and", "$or"},
        "distance_metrics": {"cosine", "euclidean", "dot_product"},
        "max_dims": 4096,
        "vector_bucket": True,
    },
    "aliyun_oss_vectors": {  # Aliyun OSS Vectors (custom REST, mock-grade, not verified on real infra)
        "topk_limit": 500,
        "metadata_string_only": False,
        "filter_ops": {
            "$eq",
            "$ne",
            "$gt",
            "$gte",
            "$lt",
            "$lte",
            "$in",
            "$nin",
            "$exists",
            "$and",
            "$or",
            "$nor",
        },  # most complete of the three
        "distance_metrics": {"cosine", "euclidean"},  # no dot_product
        "max_dims": 4096,
        "vector_bucket": True,
    },
    "qdrant": {  # local embedded (test/dev)
        "topk_limit": None,
        "metadata_string_only": False,
        "filter_ops": {"$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin", "$exists", "$and", "$or", "$nor"},
        "distance_metrics": {"cosine", "euclidean", "dot"},
        "max_dims": None,
        "vector_bucket": False,
    },
}


def validate_provider_config(provider: str, provider_config: dict, embedding_dims: int) -> None:
    """Startup validation: compare config against backend capability boundaries.

    ValueError on mismatch (failing at startup beats corrupting an index).
    """
    caps = PROVIDER_CAPABILITIES.get(provider)
    if caps is None:
        raise ValueError(f"Unknown vector backend provider: {provider!r} (options: {sorted(PROVIDER_CAPABILITIES)})")

    metric = provider_config.get("distance_metric")
    if metric and metric not in caps["distance_metrics"]:
        raise ValueError(
            f"Backend {provider} does not support distance metric {metric!r}"
            f" (supported: {sorted(caps['distance_metrics'])})"
        )

    max_dims = caps["max_dims"]
    if max_dims is not None and embedding_dims > max_dims:
        raise ValueError(f"Vector dims {embedding_dims} exceed backend {provider} cap {max_dims}")

    topk_limit = caps["topk_limit"]
    if topk_limit is not None and topk_limit <= 100:
        logger.warning(
            f"Backend {provider} topK cap is only {topk_limit}: recall window will be truncated; "
            f"for large-scale retrieval consider s3_vectors (10k) or aliyun_oss_vectors (500)"
        )
