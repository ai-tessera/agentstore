"""LanceDB-native vector store maintenance: preview and clean old versions/unverified files.

The cleanup intentionally delegates all data/index/manifest decisions to LanceDB's
``Table.optimize(cleanup_older_than=timedelta(0), delete_unverified=True)`` rather
than listing and deleting arbitrary S3 objects itself. The preview only reads the
current table stats plus S3 object metadata (LIST, no object bodies) to estimate
reclaimable space; it never runs optimize or modifies storage.
"""

from __future__ import annotations

import logging
import os
from datetime import timedelta

from .llm_client import AgentStoreConfig

logger = logging.getLogger(__name__)


class VectorCleanupError(RuntimeError):
    """Raised when vector cleanup cannot run for the configured backend/location."""


def _optimize_summary(result) -> dict:
    """Best-effort extraction of fields from LanceDB's OptimizeStats object."""
    if result is None:
        return {}
    if isinstance(result, dict):
        return result
    out = {}
    for name in (
        "fragments_removed",
        "fragments_added",
        "files_removed",
        "files_added",
        "bytes_removed",
        "bytes_added",
        "version",
    ):
        if hasattr(result, name):
            value = getattr(result, name)
            if isinstance(value, (str, int, float, bool)) or value is None:
                out[name] = value
    if not out:
        return {"repr": str(result)[:1000]}
    return out


class VectorCleanupService:
    """Preview/execute LanceDB's native cleanup on the configured lancedb_s3 table."""

    def __init__(self, config: AgentStoreConfig):
        self._config = config
        mem0_cfg = config.build_mem0_config().get("vector_store") or {}
        self.provider = mem0_cfg.get("provider")
        if self.provider != "lancedb_s3":
            raise VectorCleanupError(
                f"vector cleanup currently supports lancedb_s3 only (configured provider: {self.provider})"
            )
        self._cfg = dict(mem0_cfg.get("config") or {})
        self._s3_uri = str(self._cfg.get("s3_uri") or "").rstrip("/")
        if not self._s3_uri.startswith("s3://"):
            raise VectorCleanupError("vector_store.lancedb_s3.s3_uri must be an s3://bucket/prefix/ path")
        self.collection = str(self._cfg.get("collection_name") or "mem0")
        bucket, _, prefix = self._s3_uri[len("s3://") :].partition("/")
        if not bucket:
            raise VectorCleanupError("could not determine bucket from vector_store.lancedb_s3.s3_uri")
        self.bucket = bucket
        self.base_prefix = prefix.strip("/")
        self.table_prefix = (
            f"{self.base_prefix}/{self.collection}.lance/" if self.base_prefix else f"{self.collection}.lance/"
        )
        self.table_uri = f"s3://{self.bucket}/{self.table_prefix}"
        self._apply_lancedb_env()

    def _apply_lancedb_env(self):
        """Mirror LanceDBS3.__init__ env setup so direct lancedb.connect sees the same credentials."""
        env_map = {
            "access_key": "AWS_ACCESS_KEY_ID",
            "secret_key": "AWS_SECRET_ACCESS_KEY",
            "region_name": "AWS_REGION",
        }
        for src, dst in env_map.items():
            if self._cfg.get(src):
                os.environ[dst] = str(self._cfg[src])
        endpoint = self._cfg.get("endpoint_url")
        if endpoint:
            os.environ["AWS_ENDPOINT_URL"] = str(endpoint)
            if str(endpoint).startswith("http://"):
                os.environ["AWS_ALLOW_HTTP"] = "true"

    def _s3_client(self):
        import boto3
        from botocore.config import Config

        kwargs = {}
        if self._cfg.get("endpoint_url"):
            kwargs["endpoint_url"] = self._cfg["endpoint_url"]
        if self._cfg.get("region_name"):
            kwargs["region_name"] = self._cfg["region_name"]
        if self._cfg.get("access_key"):
            kwargs["aws_access_key_id"] = self._cfg["access_key"]
        if self._cfg.get("secret_key"):
            kwargs["aws_secret_access_key"] = self._cfg["secret_key"]
        return boto3.client(
            "s3",
            config=Config(
                s3={"payload_signing_enabled": False},
                request_checksum_calculation="when_required",
                connect_timeout=10,
                read_timeout=30,
            ),
            **kwargs,
        )

    def _list_table_objects(self) -> dict:
        """Metadata-only S3 listing of the current table directory (LIST only; no bodies)."""
        client = self._s3_client()
        paginator = client.get_paginator("list_objects_v2")
        total_objects = 0
        total_bytes = 0
        breakdown: dict[str, dict] = {}
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self.table_prefix):
            for obj in page.get("Contents", []) or []:
                key = obj.get("Key", "")
                size = int(obj.get("Size", 0) or 0)
                total_objects += 1
                total_bytes += size
                rel = key[len(self.table_prefix) :] if key.startswith(self.table_prefix) else key
                group = rel.split("/", 1)[0] if "/" in rel else "(root)"
                bucket_entry = breakdown.setdefault(group, {"objects": 0, "bytes": 0})
                bucket_entry["objects"] += 1
                bucket_entry["bytes"] += size
        return {
            "prefix": self.table_prefix,
            "objects": total_objects,
            "bytes": total_bytes,
            "breakdown": breakdown,
        }

    def _open_table(self):
        import lancedb

        db = lancedb.connect(self._s3_uri)
        return db.open_table(self.collection)

    def preview(self) -> dict:
        """Return a read-only estimate of reclaimable S3 space; never calls optimize/delete."""
        table = self._open_table()
        stats = dict(table.stats() or {})
        listing = self._list_table_objects()
        active_bytes = max(0, int(stats.get("total_bytes") or 0))
        total_bytes = int(listing["bytes"])
        fragments = (stats.get("fragment_stats") or {}).get("num_fragments")
        return {
            "table_uri": self.table_uri,
            "collection_name": self.collection,
            "provider": self.provider,
            "rows": int(stats.get("num_rows") or 0),
            "fragments": fragments,
            "indices": int(stats.get("num_indices") or 0),
            "active_data_bytes": active_bytes,
            "s3_objects": int(listing["objects"]),
            "s3_bytes": total_bytes,
            "s3_breakdown": listing["breakdown"],
            "estimated_retained_bytes": min(total_bytes, active_bytes),
            # Estimate only: subtracts current active data bytes; index/snapshot rewrite overhead is not modeled.
            "estimated_reclaim_bytes": max(0, total_bytes - active_bytes),
        }

    def cleanup(self) -> dict:
        """Execute LanceDB native cleanup: delete all older versions + unverified leftovers.

        Caller must guarantee no active service or other device/writer is using the table:
        cleanup_older_than=0 and delete_unverified=True are unsafe under concurrent readers/writers.
        """
        table = self._open_table()
        before = self._list_table_objects()
        optimize_result = table.optimize(cleanup_older_than=timedelta(0), delete_unverified=True)
        after = self._list_table_objects()
        stats = dict(table.stats() or {})
        return {
            "table_uri": self.table_uri,
            "before": before,
            "after": after,
            "reclaimed_bytes": max(0, int(before["bytes"]) - int(after["bytes"])),
            "reclaimed_objects": max(0, int(before["objects"]) - int(after["objects"])),
            "optimize_result": _optimize_summary(optimize_result),
            "rows_after": int(stats.get("num_rows") or 0),
            "fragments_after": (stats.get("fragment_stats") or {}).get("num_fragments"),
        }
