"""Local mirror of a LanceDB-on-S3 table for read caching (#4, 2026-12-05)

Reads are served from a per-version local copy of the remote dataset directory, so
the S3 data plane (fragment/vector-column streaming per query) collapses to a cheap
manifest probe plus delta downloads on version change. The remote dataset layout
(data/, _versions/, _indices/) is copied whole -- manifests are version-monotonic and
fragment files immutable, which makes the copy byte-stable and delta-syncable.

Multi-process safety (api_server / MCP / CLI are separate processes):
- sync stages into versions/<v> and flips the `current` symlink atomically
  (symlink rename is atomic on POSIX), so readers never see a half-built dataset;
- unchanged files are hardlinked from the previous version dir (zero-copy delta);
- a flock on .sync.lock serializes concurrent syncs (second process adopts the
  result after the first completes).

Degradation philosophy (same as the surrounding lancedb_s3 code): any mirror
failure returns None and the caller falls back to direct remote reads -- the mirror
must never break retrieval.
"""

import fcntl
import logging
import os
import shutil
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_COMPLETE = ".complete"  # staging dir finished marker (absent = crash mid-sync)
_GC_KEEP = 2  # current + previous version dirs retained (grace for mid-flip readers)


class LanceMirror:
    """Per-version local mirror of one LanceDB-on-S3 table (read cache).

    Args:
        root: local mirror root (e.g. ~/.agentstore/vector-mirror)
        bucket/prefix: parsed from the table's s3://bucket/prefix/ URI
        table: collection name (the remote dataset dir is <prefix><table>.lance/)
        max_bytes: skip mirroring when the remote dataset exceeds this (fallback)
        s3_client: boto3 client for list/download (injected by LanceDBS3._s3_client)
        metrics: optional callable (op, nbytes) recording mirror download traffic
            into usage accounting; None disables (documented residual gap).
    """

    def __init__(
        self,
        root: str,
        bucket: str,
        prefix: str,
        table: str,
        max_bytes: int = 512 * 1024 * 1024,
        s3_client=None,
        metrics=None,
    ):
        self._bucket = bucket
        self._remote_prefix = (prefix.rstrip("/") + "/") + f"{table}.lance/"
        self._table = table
        self._max_bytes = max_bytes
        self._s3 = s3_client
        self._metrics = metrics
        self._base = Path(root) / bucket
        self._version: int | None = None  # mirrored remote version (self._base/current)

    # ------------------------------------------------------------------
    # Remote listing / download (boto3; small object counts, single LIST page typical)
    # ------------------------------------------------------------------

    def _remote_listing(self) -> dict[str, tuple[int, str]]:
        """rel path -> (size, etag) for every object under the dataset prefix"""
        out: dict[str, tuple[int, str]] = {}
        paginator = self._s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self._bucket, Prefix=self._remote_prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                rel = key[len(self._remote_prefix) :]
                if rel:
                    out[rel] = (obj["Size"], (obj.get("ETag") or "").strip('"'))
        return out

    def _download(self, rel: str, dest: Path) -> int:
        resp = self._s3.get_object(Bucket=self._bucket, Key=self._remote_prefix + rel)
        body = resp["Body"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        n = 0
        with open(dest, "wb") as f:
            while True:
                chunk = body.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                n += len(chunk)
        if self._metrics:
            self._metrics("get", n)
        return n

    # ------------------------------------------------------------------
    # Sync
    # ------------------------------------------------------------------

    def current_root(self) -> Path:
        """lancedb.connect root of the current version (contains <table>.lance)"""
        return self._base / "current"

    def current_dataset(self) -> Path | None:
        """Local dataset dir of the currently flipped version (None if never synced)"""
        cur = self._base / "current"
        ds = cur / f"{self._table}.lance"
        return ds if ds.exists() else None

    def ensure(self, version: int) -> Path | None:
        """Return the local dataset dir for the given remote version, syncing if needed.

        None on any failure/over-cap -- caller falls back to direct remote reads.
        """
        try:
            if self._version == version:
                ds = self.current_dataset()
                if ds is not None:
                    return ds
            self._base.mkdir(parents=True, exist_ok=True)
            lock_path = self._base / ".sync.lock"
            with open(lock_path, "a+b") as lock_fd:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)  # serialize cross-process syncs
                try:
                    # Re-check after acquiring: another process may have done the work
                    adopted = self._adopt_if_complete(version)
                    if adopted is not None:
                        cur = self._base / "current"
                        if not cur.exists() or cur.resolve() != self._staging_dir(version).resolve():
                            self._flip(version)  # crash left complete staging without flip
                        self._gc_old_versions()
                        self._version = version
                        return adopted
                    staging = self._sync_locked(version)
                    if staging is None:
                        return None
                    self._flip(version)
                    self._gc_old_versions()
                    self._version = version
                    return self._base / "current" / f"{self._table}.lance"
                finally:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except Exception as e:
            logger.warning(f"Mirror ensure failed (fallback to remote reads): {e}")
            return None

    def _staging_dir(self, version: int) -> Path:
        return self._base / "versions" / str(version)

    def _adopt_if_complete(self, version: int) -> Path | None:
        staging = self._staging_dir(version)
        if (staging / _COMPLETE).exists():
            return staging / f"{self._table}.lance"
        return None

    def _sync_locked(self, version: int) -> Path | None:
        """Build versions/<version> from the remote listing (crash-safe staging).

        Unchanged files are hardlinked from the current dataset dir (immutable
        fragments -> zero-copy delta); only new/changed objects are downloaded.
        """
        listing = self._remote_listing()
        total = sum(size for size, _ in listing.values())
        if total > self._max_bytes:
            logger.warning(
                f"Mirror skipped: remote dataset {total / 1e6:.1f}MB exceeds cap {self._max_bytes / 1e6:.0f}MB"
            )
            return None
        table_rel = f"{self._table}.lance"
        prev_ds = self.current_dataset()
        tmp = self._base / "versions" / f".{version}.tmp-{os.getpid()}"
        shutil.rmtree(tmp, ignore_errors=True)
        stage_ds = tmp / table_rel
        for rel, (size, etag) in listing.items():
            dest = stage_ds / rel
            prev_file = prev_ds / rel if prev_ds else None
            if prev_file is not None and prev_file.exists() and prev_file.stat().st_size == size:
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.link(prev_file, dest)  # zero-copy delta: immutable fragment file
            else:
                self._download(rel, dest)
        (tmp / _COMPLETE).write_text(str(time.time()))
        staging = self._staging_dir(version)
        shutil.rmtree(staging, ignore_errors=True)
        os.rename(tmp, staging)  # complete dir appears atomically
        return staging

    def _flip(self, version: int) -> None:
        """Atomically repoint `current` at versions/<version> (symlink rename)"""
        tmp_link = self._base / f".current.tmp-{os.getpid()}"
        target = os.path.relpath(self._staging_dir(version), self._base)
        if tmp_link.exists():
            tmp_link.unlink()
        tmp_link.symlink_to(target)
        os.rename(tmp_link, self._base / "current")

    def _gc_old_versions(self) -> None:
        """Keep the newest _GC_KEEP version dirs; older ones are reclaimed.

        Fragments shared across retained versions are hardlinks, so reclamation
        only frees space when a compaction rewrote the file set.
        """
        versions_dir = self._base / "versions"
        if not versions_dir.exists():
            return
        dirs = sorted(
            (d for d in versions_dir.iterdir() if d.is_dir() and d.name.isdigit()),
            key=lambda d: int(d.name),
        )
        for old in dirs[:-_GC_KEEP]:
            shutil.rmtree(old, ignore_errors=True)

    def wipe(self) -> None:
        """Drop the whole mirrored table state (collection deleted remotely)"""
        shutil.rmtree(self._base, ignore_errors=True)
        self._version = None
