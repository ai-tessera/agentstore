"""LanceDB on S3 as a Mem0 VectorStore provider

================================================================================
Design overview
================================================================================

This module implements Mem0's `VectorStoreBase` interface, plugging LanceDB
(embedded vector engine) into the Mem0 memory engine. Vector data is stored
as Lance columnar files in S3-compatible object storage.

[Architecture]
  Mem0 Memory
    └── vector_store: LanceDBS3 (implements Mem0 VectorStoreBase)
          └── LanceDB (embedded engine)
                └── S3 plain bucket (Lance columnar files)
                      ├── data/*.lance       (vector data, MB-scale files)
                      ├── _versions/*.manifest
                      └── _transactions/*.txn

[vs. vector-bucket approach]
  - Vector bucket: retrieval runs server-side (query_vectors API), currently
    unavailable on public network
  - LanceDB on S3: retrieval runs client-side (embedded engine), data lives
    in a plain S3 bucket

[Advantages]
  - No topK limit (mobilecloud vector bucket caps topK=30; LanceDB is unbounded)
  - No vendor API lock-in (standard S3 + Lance format)
  - Cross-platform (Windows/Mac/Linux embedded)
  - Only 1 plain bucket needed (files + vectors coexist)

[Notes]
  - LanceDB S3 reads after writes are strongly consistent (Lance format guarantee)
  - Large index files must be downloaded locally for retrieval (fine for
    personal-scale indexes)
================================================================================
"""

import logging
import os
import threading
import time
from datetime import timedelta

from mem0.vector_stores.base import VectorStoreBase
from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Error signatures of multi-device concurrent write conflicts
# (LanceDB optimistic concurrency control errors; retry usually succeeds)
_CONCURRENT_MARKERS = (
    "too many concurrent",
    "concurrently modified",
    "concurrently created",
    "concurrent commit",
    "concurrent transaction",
    "preempted",
    "commit conflict",
)


def _is_concurrent_error(err: Exception) -> bool:
    msg = str(err).lower()
    return any(m in msg for m in _CONCURRENT_MARKERS)


def _mirror_metrics(op: str, nbytes: int) -> None:
    """Attribute mirror delta downloads to the vectors S3 scope (#4 V6).

    The mirror's boto3 reads bypass lancedb's native metrics recorder, so they are
    recorded through the module-level accessor; unwired processes (one-shot CLI,
    tests) degrade to a no-op.
    """
    try:
        from agentstore.usage import record_s3

        record_s3(op, nbytes, scope="vectors")
    except Exception:
        pass


def commit_with_retry(fn, max_attempts: int = 6, base_wait: float = 0.5):
    """LanceDB concurrent-write retry (plan A: multi-device write conflict handling)

    LanceDB commits use optimistic concurrency control: on detecting a
    concurrent modification it raises; re-reading the latest manifest and
    recommitting usually succeeds. Exponential backoff + jitter retry;
    other error types are raised directly.

    Usage: commit_with_retry(lambda: self._table.add(data))
    """
    import random

    last_err = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as e:
            if not _is_concurrent_error(e):
                raise
            last_err = e
            wait = min(base_wait * (2**attempt), 8.0) + random.uniform(0, 0.2)
            logger.warning(
                f"LanceDB concurrent write conflict (attempt {attempt + 1}/{max_attempts}), "
                f"retrying in {wait:.1f}s: {e}"
            )
            time.sleep(wait)
    raise last_err


class OutputData(BaseModel):
    """Mem0 standard output format"""

    id: str | None
    score: float | None
    payload: dict | None


class LanceDBS3(VectorStoreBase):
    """LanceDB on S3 Mem0 VectorStore implementation

    Args:
        s3_uri: S3 path (e.g. s3://bucket/vectors/)
        collection_name: table name (Mem0 collection ≈ LanceDB table)
        embedding_model_dims: vector dimensions
        endpoint_url: S3-compatible endpoint (e.g. http://eos.jinan.cmecloud.cn)
        region_name: region
        access_key: access key
        secret_key: secret key
        hybrid: whether to join mem0 hybrid retrieval (provides the
            keyword_search/BM25 leg). Requires a LanceDB FTS index; when the
            index is unavailable keyword_search returns None and mem0
            automatically degrades to pure semantic retrieval.
    """

    # Read-path manifest refresh throttle (class-level defaults so objects
    # constructed via __new__ in tests work without __init__).
    _last_refresh: float = 0.0
    _refresh_ttl_s: float = 2.0

    def __init__(
        self,
        s3_uri: str,
        collection_name: str = "mem0",
        embedding_model_dims: int = 2560,
        distance_metric: str = "cosine",
        endpoint_url: str | None = None,
        region_name: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        embedder_model: str | None = None,
        hybrid: bool = True,
        optimize_every_commits: int = 50,
        optimize_on_open_fragments: int = 20,
        local_mirror_enabled: bool = True,
        local_mirror_path: str | None = None,
        local_mirror_max_bytes: int = 512 * 1024 * 1024,
    ):
        import lancedb

        # Configure S3-compatible endpoint (LanceDB reads these env vars via object_store)
        if access_key:
            os.environ["AWS_ACCESS_KEY_ID"] = access_key
        if secret_key:
            os.environ["AWS_SECRET_ACCESS_KEY"] = secret_key
        if region_name:
            os.environ["AWS_REGION"] = region_name
        if endpoint_url:
            os.environ["AWS_ENDPOINT_URL"] = endpoint_url
            if endpoint_url.startswith("http://"):
                os.environ["AWS_ALLOW_HTTP"] = "true"

        self.s3_uri = s3_uri.rstrip("/") + "/"
        self.collection_name = collection_name
        self.embedding_model_dims = embedding_model_dims
        self.distance_metric = distance_metric
        self.embedder_model = embedder_model
        self._hybrid = hybrid
        # Periodic optimize cadence (0 disables). Lance manifests accumulate one entry per
        # commit and each commit rewrites the manifest listing (O(N^2) growth in objects and
        # in per-commit native memory -- 2026-11-25 production evidence: 14.58GB manifests vs
        # 0.14GB real data after ~4.3k commits, RSS climbing to OOM over multi-day runs).
        self._optimize_every_commits = optimize_every_commits
        self._commits_since_optimize = 0
        self._optimize_lock = threading.Lock()
        # Open-time one-shot optimize (F5, 2026-12-03): _commits_since_optimize is
        # in-process and resets on restart, so the cadence optimize above can starve on
        # low-write profiles (production evidence: 75 fragments / 167 transaction files on
        # a 21MB table, optimize never effective). A fragment-count check at table open
        # backstops it; 0 disables.
        self._optimize_on_open_fragments = optimize_on_open_fragments
        self._optimize_on_open_done = False
        # Keep credentials for _meta.json read/write (direct boto3)
        self._endpoint_url = endpoint_url
        self._region_name = region_name
        self._access_key = access_key
        self._secret_key = secret_key
        # Local read mirror (#4, 2026-12-05): per-version local copy of the remote dataset;
        # read paths are served from disk so the S3 data plane (fragment/vector-column
        # streaming per query) collapses to manifest probes + delta downloads on version
        # change. Writes stay on the remote handle; any mirror failure falls back to
        # direct remote reads (no new failure mode). Kill switch: local_mirror_enabled=false.
        self._local_mirror_enabled = local_mirror_enabled
        self._local_mirror_path = local_mirror_path or os.path.join(
            os.path.expanduser("~"), ".agentstore", "vector-mirror"
        )
        self._local_mirror_max_bytes = local_mirror_max_bytes
        self._mirror = None  # LanceMirror, lazily created once the remote handle exists
        self._mirror_db = None  # local lancedb connection for the flipped version
        self._mirror_table = None
        self._mirror_table_version: int | None = None

        try:
            self.db = lancedb.connect(self.s3_uri)
        except Exception as e:
            # lancedb/object_store Rust native errors are extremely long and unreadable;
            # missing bucket is a top first-install error, translate into actionable guidance
            if "NoSuchBucket" in str(e):
                bucket = self.s3_uri.split("://", 1)[-1].split("/", 1)[0]
                raise RuntimeError(
                    f"Bucket {bucket} does not exist ({self.s3_uri}) — create it first"
                    f" (mc mb <alias>/{bucket} or the object storage console),"
                    f" or check that storage.s3.bucket and"
                    f" vector_store.lancedb_s3.s3_uri in config.yaml match"
                ) from e
            raise
        self._table = None
        self._ensure_table()
        self._ensure_fts_index()

    def _ensure_fts_index(self):
        """Ensure the FTS index on payload_json exists (prerequisite for hybrid retrieval)

        Creates the index if missing (existing rows are indexed automatically;
        newly written rows are covered by LanceDB WAL fallback). Tokenizer is
        ICU: `simple` turns whole Chinese sentences into a single unusable
        token, `ngram` fails on short queries (length < ngram_min_length);
        ICU does CJK word segmentation and stays compatible with alphanumeric
        words. On failure, degrade to pure vector retrieval — service
        availability is unaffected.
        """
        if not self._hybrid:
            return
        try:
            existing = self._table.list_indices()
            if any(getattr(idx, "index_type", "") == "FTS" for idx in existing):
                return
            from lancedb.index import FTS

            self._table.create_index(
                "payload_json",
                config=FTS(base_tokenizer="icu"),
                wait_timeout=None,
            )
            logger.info(f"Table '{self.collection_name}' FTS index created (icu tokenizer)")
        except Exception as e:
            # Concurrent index creation from two devices: re-check; success if it now exists
            try:
                if any(getattr(idx, "index_type", "") == "FTS" for idx in self._table.list_indices()):
                    return
            except Exception:
                pass
            logger.warning(f"FTS index creation failed, degrading to pure vector retrieval: {e}")
            self._hybrid = False

    def _ensure_table(self):
        """Ensure table exists, create if missing (creation can also hit multi-device conflicts, so retry)"""
        created = False
        if self.collection_name in self.db.table_names():
            self._table = self.db.open_table(self.collection_name)
            logger.info(f"Table '{self.collection_name}' already exists")
        else:
            import pyarrow as pa

            schema = pa.schema(
                [
                    ("id", pa.string()),
                    ("vector", pa.list_(pa.float32(), self.embedding_model_dims)),
                    ("payload_json", pa.string()),
                ]
            )

            def _create():
                # Concurrent creation: another device may have created it; open instead
                try:
                    return self.db.create_table(self.collection_name, schema=schema)
                except Exception as e:
                    if self.collection_name in self.db.table_names():
                        return self.db.open_table(self.collection_name)
                    raise e

            self._table = commit_with_retry(_create)
            created = True
            logger.info(f"Table '{self.collection_name}' created")

        # Embedder identity persistence: write on table creation, verify on open (model/dims change detectable)
        self._sync_embedder_meta(created)
        self._maybe_optimize_on_open()

    def _maybe_optimize_on_open(self) -> None:
        """One-shot fragment-count check at table open (F5). Triggers a bounded
        optimize when the fragment count exceeds the configured threshold; concurrent
        devices may each run it once -- duplicate maintenance under Lance optimistic
        commit, no correctness issue. Failures are logged and swallowed: optimize is
        maintenance and must never break the open path (same philosophy as _note_commit).
        """
        if self._optimize_on_open_done or not self._optimize_on_open_fragments:
            return
        self._optimize_on_open_done = True
        try:
            stats = self._table.stats()
            frags = (stats.get("fragment_stats") or {}).get("num_fragments", stats.get("num_fragments"))
            if frags is None or frags <= self._optimize_on_open_fragments:
                return
            self._table.optimize(cleanup_older_than=timedelta(hours=1))
            self._commits_since_optimize = 0
            logger.info(
                f"lancedb_s3 open-time optimize done ({frags} fragments exceeded "
                f"threshold {self._optimize_on_open_fragments})"
            )
        except Exception as e:
            logger.warning(f"open-time optimize failed (non-fatal, maintenance only): {e}")

    def _refresh(self, force: bool = False):
        """Refresh the table handle to the latest committed version (multi-device read-your-writes, F7/#19).

        LanceDB embedded handles cache a manifest snapshot: after another
        process/device commits, this handle's reads (search/get/list) and
        conditional writes (delete/update row matching) cannot see the new
        version, breaking read-then-write logic such as idempotency gates,
        generational writes and dedup. checkout_latest before each operation
        aligns to the latest version at the cost of one manifest GET.

        Read paths throttle to at most one manifest GET per _refresh_ttl_s
        (2s) -- slightly stale search results are acceptable. Write paths
        inside commit_with_retry callbacks must always refresh (force=True)
        or the retry loop will hit the same version conflict indefinitely.

        Degradation: checkout_latest unavailable (older lancedb) → reopen
        table; still failing → log warning and keep stale view (introduces no
        new failure mode; caller's existing logic is the fallback).
        """
        now = time.monotonic()
        if not force and now - self._last_refresh < self._refresh_ttl_s:
            return
        self._last_refresh = now
        try:
            self._table.checkout_latest()
        except AttributeError:
            try:
                self._table = self.db.open_table(self.collection_name)
            except Exception as e:
                logger.warning(f"Table handle reopen failed, keeping stale view: {e}")
        except Exception as e:
            logger.warning(f"Table version refresh failed, keeping stale view: {e}")

    def _read_table(self):
        """Read handle: local mirror when synced to the remote version, else remote (#4).

        Reads already tolerate <= _refresh_ttl_s staleness (_refresh throttles manifest
        probes); the mirror preserves that contract by syncing to the remote handle's
        checked-out version. After our own commits the forced refresh advances the remote
        handle's version, so the mirror resyncs and read-your-writes holds within the
        process. Any failure degrades to direct remote reads -- the mirror must never
        break retrieval.
        """
        if not getattr(self, "_local_mirror_enabled", False):  # bare __new__ doubles -> remote reads
            return self._table
        try:
            version = getattr(self._table, "version", None)
            if version is None:  # older lancedb without version probe -> remote reads
                return self._table
            version = int(version)
            if self._mirror is None:
                from agentstore.vector_stores.lancedb_mirror import LanceMirror

                bucket, _, rest = self.s3_uri.split("://", 1)[1].partition("/")
                self._mirror = LanceMirror(
                    root=self._local_mirror_path,
                    bucket=bucket,
                    prefix=rest,
                    table=self.collection_name,
                    max_bytes=self._local_mirror_max_bytes,
                    s3_client=self._s3_client(),
                    metrics=_mirror_metrics,  # attribute downloads to vectors scope (#4 V6)
                )
            dataset = self._mirror.ensure(version)
            if dataset is None:
                return self._table
            if self._mirror_table is None or self._mirror_table_version != version:
                import lancedb

                self._mirror_db = lancedb.connect(str(self._mirror.current_root()))
                self._mirror_table = self._mirror_db.open_table(self.collection_name)
                self._mirror_table_version = version
            return self._mirror_table
        except Exception as e:
            logger.warning(f"Local mirror read failed (fallback to remote): {e}")
            return self._table

    def _note_commit(self):
        """Count a successful commit; run a bounded optimize at the configured cadence.

        cleanup_older_than=1h deletes versions older than an hour while keeping recent
        ones, so concurrent readers pinned to a recent snapshot stay safe
        (cleanup_older_than=0 is only safe with all writers stopped -- see
        benchmark-testing.md pitfalls). Optimize runs inline at the triggering commit;
        at this cadence the manifest is small so it completes in seconds. A concurrent
        second trigger is skipped via the non-blocking lock. Failures are logged and
        swallowed: optimize is maintenance and must never break the write path; the
        counter is kept so the next commit retries."""
        self._commits_since_optimize += 1
        if not self._optimize_every_commits or self._commits_since_optimize < self._optimize_every_commits:
            return
        if not self._optimize_lock.acquire(blocking=False):
            return
        try:
            if self._commits_since_optimize < self._optimize_every_commits:
                return
            self._table.optimize(cleanup_older_than=timedelta(hours=1))
            self._commits_since_optimize = 0
            logger.info(f"lancedb_s3 periodic optimize done (cadence {self._optimize_every_commits} commits)")
        except Exception as e:
            logger.warning(f"periodic optimize failed (retried at next cadence): {e}")
        finally:
            self._optimize_lock.release()

    # ------------------------------------------------------------------
    # Embedder identity metadata (vectors/_meta.json)
    # ------------------------------------------------------------------

    def _s3_client(self):
        import boto3
        from botocore.config import Config

        kwargs = {}
        if self._endpoint_url:
            kwargs["endpoint_url"] = self._endpoint_url
        if self._region_name:
            kwargs["region_name"] = self._region_name
        if self._access_key:
            kwargs["aws_access_key_id"] = self._access_key
        if self._secret_key:
            kwargs["aws_secret_access_key"] = self._secret_key
        return boto3.client(
            "s3",
            config=Config(
                s3={"payload_signing_enabled": False},
                request_checksum_calculation="when_required",
                # Same stale keep-alive rationale as S3FileStorage: fail fast on a
                # silently dead idle connection instead of stalling past the CLI timeout.
                connect_timeout=10,
                read_timeout=15,
            ),
            **kwargs,
        )

    def _meta_bucket_key(self) -> tuple[str, str]:
        """s3://bucket/prefix/ → (bucket, prefix/_meta.json)"""
        path = self.s3_uri.replace("s3://", "").rstrip("/")
        bucket, _, prefix = path.partition("/")
        key = f"{prefix}/_meta.json" if prefix else "_meta.json"
        return bucket, key

    def _table_vector_dims(self) -> int | None:
        """Read the vector field dimension from the table's actual schema (None if unreadable)"""
        try:
            for field in self._table.schema:
                if field.name == "vector":
                    # pa.list_(pa.float32(), N) → list_size = N
                    return getattr(field.type, "list_size", None)
        except Exception:
            return None
        return None

    def _sync_embedder_meta(self, created: bool):
        """Sync embedder identity metadata to S3 (vectors/_meta.json)

        - New table: write current embedder identity (model name + dims)
        - Existing table: read and verify — backfill from current config if
          meta is missing; warn clearly on dims mismatch or model change
          (vector space incompatible, retrieval will fail)
        """
        import json
        import time

        try:
            s3 = self._s3_client()
        except Exception as e:
            logger.warning(f"embedder meta S3 client init failed (skipping check): {e}")
            return
        bucket, key = self._meta_bucket_key()
        current = {
            "embedder_model": self.embedder_model or "unknown",
            "embedding_dims": self.embedding_model_dims,
        }

        if created:
            meta = {**current, "created_at": time.time()}
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=json.dumps(meta, ensure_ascii=False).encode("utf-8"),
                ContentLength=len(json.dumps(meta, ensure_ascii=False).encode("utf-8")),
            )
            logger.info(
                f"embedder meta written to s3://{bucket}/{key} ({current['embedder_model']}, "
                f"{current['embedding_dims']} dims)"
            )
            return

        # Existing table: read and verify
        try:
            resp = s3.get_object(Bucket=bucket, Key=key)
            meta = json.loads(resp["Body"].read().decode("utf-8"))
        except s3.exceptions.ClientError as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "NoSuchBucket", "404"):
                # Legacy table without meta: check actual schema dims first, then backfill or warn
                table_dims = self._table_vector_dims()
                if table_dims is not None and table_dims != current["embedding_dims"]:
                    logger.warning(
                        f"⚠️ Embedder dims mismatch (legacy table without meta): table schema is {table_dims} dims, "
                        f"current config {current['embedder_model']} ({current['embedding_dims']} dims). "
                        f"Vector writes will fail and retrieval is unavailable — restore the original model, "
                        f"or drop table {self.collection_name} and rebuild."
                    )
                    return
                meta = {**current, "created_at": time.time(), "backfilled": True}
                body = json.dumps(meta, ensure_ascii=False).encode("utf-8")
                s3.put_object(Bucket=bucket, Key=key, Body=body, ContentLength=len(body))
                logger.info(
                    f"embedder meta missing on legacy table, backfilled from current config "
                    f"({current['embedder_model']}, {current['embedding_dims']} dims)"
                )
            else:
                logger.warning(f"embedder meta read failed (skipping check): {e}")
            return

        meta_dims = meta.get("embedding_dims")
        meta_model = meta.get("embedder_model", "unknown")
        if meta_dims != current["embedding_dims"]:
            logger.warning(
                f"⚠️ Embedder dims mismatch: bucket vector table was created by {meta_model} ({meta_dims} dims), "
                f"current config is {current['embedder_model']} ({current['embedding_dims']} dims). "
                f"Vector spaces are incompatible; retrieval will fail or error — restore the original model, "
                f"or drop table {self.collection_name} and rebuild."
            )
        elif (
            current["embedder_model"] != "unknown"
            and meta_model != "unknown"
            and meta_model != current["embedder_model"]
        ):
            logger.warning(
                f"⚠️ Embedder model changed: bucket table was created by {meta_model}, "
                f"current config uses {current['embedder_model']}. "
                f"Same dimensions but semantically different vector space; retrieval quality will degrade "
                f"significantly — restoring the original model or rebuilding the table is recommended."
            )

    @staticmethod
    def _normalize_metadata(payload: dict | None) -> str:
        """Serialize metadata to a JSON string (LanceDB stores it in a string column)"""
        if not payload:
            return "{}"
        import json

        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _parse_metadata(payload_json: str) -> dict:
        """Deserialize metadata"""
        import json

        try:
            return json.loads(payload_json)
        except (json.JSONDecodeError, TypeError):
            return {}

    def _distance_to_score(self, raw_distance: float | None) -> float | None:
        """Convert distance to similarity score (Mem0 expects higher = more similar, [0,1])"""
        if raw_distance is None:
            return None
        if self.distance_metric == "euclidean":
            return 1.0 / (1.0 + raw_distance)
        return max(0.0, 1.0 - raw_distance)

    def _to_output(self, row: dict) -> OutputData:
        return OutputData(
            id=row.get("id"),
            score=self._distance_to_score(row.get("_distance")),
            payload=self._parse_metadata(row.get("payload_json", "{}")),
        )

    # ------------------------------------------------------------------
    # VectorStoreBase abstract method implementations
    # ------------------------------------------------------------------

    def create_col(self, name, vector_size, distance):
        """Create table (LanceDB table ≈ Mem0 collection)"""
        self._ensure_table()

    def insert(self, vectors, payloads=None, ids=None):
        """Batch-write vectors"""
        data = []
        for i, vec in enumerate(vectors):
            data.append(
                {
                    "id": ids[i],
                    "vector": vec,
                    "payload_json": self._normalize_metadata(payloads[i] if payloads else {}),
                }
            )

        def _add():
            self._refresh(force=True)  # On conflict retry, rebase the commit on the latest version
            self._table.add(data)

        commit_with_retry(_add)
        self._note_commit()

    def search(self, query, vectors, top_k=5, filters=None):
        """Similarity search (LanceDB has no topK limit)

        Note: the metric must be passed explicitly, otherwise LanceDB
        defaults to L2 distance, breaking the score conversion formula
        (1 - distance) which assumes cosine-range distances.

        Keep pure cosine score semantics ([0,1]): mem0 v1.1's hybrid pipeline
        takes this method's return value as the semantic score and fuses it
        with keyword_search's BM25 score itself (candidates whose semantic
        score falls below threshold=0.1 are dropped outright), so no other
        scale such as RRF may be mixed in here.
        """
        metric_map = {"cosine": "cosine", "euclidean": "l2", "dot_product": "dot"}
        lance_metric = metric_map.get(self.distance_metric, "cosine")
        # With client-side filter semantics, recall must be widened before
        # filtering: sparse types (e.g. rule at only 1/761 of rows) would
        # never reach the raw top_k and filter to empty (found in production).
        # LanceDB embedded full-table scan cost is linear in limit, so
        # widening to 500 is negligible at small-to-medium scale.
        fetch_k = max(top_k * 20, 500) if filters else top_k
        self._refresh()
        results = self._read_table().search(vectors).metric(lance_metric).limit(fetch_k).to_list()
        outputs = [self._to_output(r) for r in results]

        # Client-side filtering (LanceDB where support is limited; filters handled client-side)
        if filters:
            outputs = [o for o in outputs if o.payload and all(o.payload.get(k) == v for k, v in filters.items())][
                :top_k
            ]
        return outputs

    def keyword_search(self, query, top_k=5, filters=None):
        """BM25 full-text search (the keyword leg of mem0 v1.1's hybrid pipeline)

        Contract: return raw BM25 scores (unbounded, larger = more relevant);
        mem0 sigmoid-normalizes them and fuses with the semantic score.
        Returning None means unsupported/unavailable (mem0 degrades to pure
        semantic). Returns None when hybrid=False or the FTS index/query
        fails — never affects the main retrieval path.
        """
        if not getattr(self, "_hybrid", False) or not query:
            return None
        # Same widen-then-filter strategy as search() (client-side filter semantics)
        fetch_k = max(top_k * 20, 500) if filters else top_k
        try:
            self._refresh()
            results = self._read_table().search(query, query_type="fts").limit(fetch_k).to_list()
        except Exception as e:
            logger.warning(f"FTS search failed, mem0 degrading to pure semantic: {e}")
            return None
        outputs = [
            OutputData(
                id=r.get("id"),
                score=r.get("_score"),
                payload=self._parse_metadata(r.get("payload_json", "{}")),
            )
            for r in results
        ]
        if filters:
            outputs = [o for o in outputs if o.payload and all(o.payload.get(k) == v for k, v in filters.items())][
                :top_k
            ]
        return outputs

    def upsert(self, vectors, payloads=None, ids=None):
        """Idempotent write by id (full-row update if exists, insert otherwise).

        Managed singleton cards only (F7/#20b).

        merge_insert commits atomically: retries, cross-device replays and
        concurrent double-writes all converge to a single row, structurally
        eliminating duplicate rows under deterministic IDs (plain insert
        appends a copy for the same id).
        """
        data = []
        for i, vec in enumerate(vectors):
            data.append(
                {
                    "id": ids[i],
                    "vector": vec,
                    "payload_json": self._normalize_metadata(payloads[i] if payloads else {}),
                }
            )

        def _upsert():
            self._refresh(force=True)
            (self._table.merge_insert("id").when_matched_update_all().when_not_matched_insert_all().execute(data))

        commit_with_retry(_upsert)

    def delete(self, vector_id):
        """Delete by id (refresh first: rows written by other devices must also match — generational-write scenario)."""

        def _del():
            self._refresh(force=True)
            self._table.delete(f"id = '{vector_id}'")

        commit_with_retry(_del)
        self._note_commit()

    def update(self, vector_id, vector=None, payload=None):
        """Update a vector (delete old record, then insert new one)"""
        self.delete(vector_id)
        if vector is not None:
            self.insert(vectors=[vector], payloads=[payload], ids=[vector_id])

    def get(self, vector_id) -> OutputData | None:
        """Read by id"""
        self._refresh()
        results = self._read_table().search().where(f"id = '{vector_id}'").limit(1).to_list()
        if not results:
            return None
        return self._to_output(results[0])

    def count_rows(self, filter: str | None = None) -> int:
        """Count rows with Lance predicate pushdown (client-side column projection: only the
        columns referenced by `filter` are range-GET from S3, the vector column is never
        read). Read path: same refresh throttle as get/list."""
        self._refresh()
        return self._read_table().count_rows(filter=filter)

    def list_cols(self):
        """List all tables"""
        return self.db.table_names()

    def delete_col(self):
        """Drop the table"""
        self.db.drop_table(self.collection_name)
        self._mirror_table, self._mirror_table_version = None, None
        if self._mirror is not None:
            self._mirror.wipe()  # mirror state follows the remote delete (#4)

    def col_info(self):
        """Table metadata"""
        self._refresh()
        return {
            "name": self.collection_name,
            "count": self._table.count_rows(),
            "schema": str(self._table.schema),
        }

    def list_page(self, filter_pred: str, limit: int, offset: int):
        """Server-side paginated list (2026-12-04): Lance predicate pushdown + limit/offset
        on the empty query builder, non-vector column projection. Used by the REST
        /v3/memories/ paginated path -- one page of payload_json rows instead of the full
        pool (~20MB materialization -> ~page_size rows). Ordering is Lance native row order
        (unspecified; upserts may move updated rows to the tail)."""
        self._refresh()
        cols = [name for name in self._table.schema.names if name != "vector"]
        results = self._read_table().search().select(cols).where(filter_pred).limit(limit).offset(offset).to_list()
        return [self._to_output(r) for r in results]

    def list(self, filters=None, top_k=None):
        """List all vectors"""
        self._refresh()
        # The delete_session cascade does full-pool scans through this surface with an
        # explicit 1M cap (mem0 get_all's 10k cap silently truncated crowded namespaces
        # before, deleted_memories:0 on a 455-memory session, 2026-11-26).
        # Column projection (F4, 2026-12-03): exclude the vector column from the scan.
        # Full-column materialization measured ~2.46GB per get_all on a 21MB table
        # (117x amplification over 75 uncompacted fragments); reading only id/payload_json
        # (the columns _to_output and client-side filters actually consume) removes the
        # 1024-dim float32 payload from every fragment read. LanceDB >=0.41 supports
        # .select() on an empty query builder; any failure falls back to the full scan.
        limit = top_k or 1_000_000
        try:
            cols = [name for name in self._table.schema.names if name != "vector"]
            results = self._read_table().search().select(cols).limit(limit).to_list()
        except Exception as e:
            logger.warning(f"column-projected list failed, falling back to full-column scan: {e}")
            results = self._read_table().search().limit(limit).to_list()
        outputs = [self._to_output(r) for r in results]
        if filters:
            outputs = [o for o in outputs if o.payload and all(o.payload.get(k) == v for k, v in filters.items())]
        return [outputs]

    def list_with_vectors(self) -> "list[dict]":
        """List all records including vector data — migration source read surface (p7 migrate vectors)

        Not a mem0 interface method; dedicated to migration/export.
        Returns [{"id", "vector", "payload"}].
        """
        self._refresh()
        results = self._read_table().search().limit(1_000_000).to_list()
        return [
            {
                "id": r.get("id"),
                "vector": list(r.get("vector") or []),
                "payload": self._parse_metadata(r.get("payload_json", "{}")),
            }
            for r in results
        ]

    def reset(self):
        """Reset: drop and recreate the table"""
        logger.warning(f"Resetting table {self.collection_name}")
        self.delete_col()
        time.sleep(1)
        self._ensure_table()


# ==============================================================================
# Runtime registration into Mem0
# ==============================================================================


def register_lancedb_s3():
    """Register the lancedb_s3 provider into Mem0"""
    import sys
    from types import ModuleType

    from mem0.utils.factory import VectorStoreFactory
    from mem0.vector_stores.configs import VectorStoreConfig
    from pydantic import BaseModel as PydanticBaseModel
    from pydantic import Field

    class LanceDBS3Config(PydanticBaseModel):
        s3_uri: str = Field(description="S3 path (e.g. s3://bucket/vectors/)")
        collection_name: str = Field("mem0", description="table name")
        embedding_model_dims: int = Field(2560, description="vector dimensions")
        distance_metric: str = Field("cosine", description="distance metric")
        endpoint_url: str | None = Field(None, description="S3-compatible endpoint")
        region_name: str | None = Field(None, description="region")
        access_key: str | None = Field(None, description="access key")
        secret_key: str | None = Field(None, description="secret key")
        embedder_model: str | None = Field(None, description="embedder model name (_meta.json identity persistence)")
        optimize_every_commits: int = Field(
            50,
            description="run optimize+cleanup(>1h versions) every N commits to bound manifest growth; 0 disables",
        )
        optimize_on_open_fragments: int = Field(
            20,
            description="one-shot optimize at table open when fragment count exceeds this threshold; 0 disables",
        )
        hybrid: bool = Field(
            True, description="join mem0 hybrid retrieval (keyword_search/BM25 leg); auto-degrades if FTS unavailable"
        )

        model_config = {"arbitrary_types_allowed": True}

    config_module = ModuleType("mem0.configs.vector_stores.lancedb_s3")
    config_module.LanceDBS3Config = LanceDBS3Config
    sys.modules["mem0.configs.vector_stores.lancedb_s3"] = config_module

    VectorStoreConfig._provider_configs.default["lancedb_s3"] = "LanceDBS3Config"
    VectorStoreFactory.provider_to_class["lancedb_s3"] = "agentstore.vector_stores.lancedb_s3.LanceDBS3"

    logger.info("✅ lancedb_s3 provider registered into Mem0")
    return LanceDBS3Config
