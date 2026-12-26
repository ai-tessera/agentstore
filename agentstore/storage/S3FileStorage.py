"""Forked from cognee/infrastructure/files/storage/S3FileStorage.py (Apache 2.0)
Adapted: boto3 replaces s3fs; config is passed via constructor (independent of the Cognee config system).
"""

import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import BinaryIO

from ..usage import current_s3_scope
from .FileBufferedReader import FileBufferedReader
from .read_cache import ReadCache, _read_cached_with_etag
from .run_async import run_async
from .storage import Storage

logger = logging.getLogger(__name__)

WRITE_CHUNK_SIZE = 4 * 1024 * 1024


class S3FileStorage(Storage):
    """Manage S3 file storage operations on S3-compatible storage (boto3 implementation)."""

    _metrics = None  # Optional S3Metrics for operation tracking

    def __init__(
        self,
        storage_path: str,
        endpoint_url: str | None = None,
        region: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        s3_metrics=None,
    ):
        import boto3
        from botocore.config import Config

        self.storage_path = storage_path
        self._bucket, self._prefix = self._parse_s3_path(storage_path)
        self._metrics = s3_metrics
        self._read_cache = ReadCache()

        self.s3 = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            # EOS HTTPS does not support chunked transfer encoding; must disable
            config=Config(
                s3={"payload_signing_enabled": False},
                request_checksum_calculation="when_required",
                # Idle keep-alive connections die silently behind NAT: a reused dead
                # connection stalls until the 60s default read timeout while the CLI
                # gives up at 30s (observed as spurious "Request timeout" on a healthy
                # service). Fail fast and let botocore retry idempotent calls on a
                # fresh connection (~15s worst case instead of ~90s).
                connect_timeout=10,
                read_timeout=15,
            ),
        )

    @staticmethod
    def _parse_s3_path(path: str) -> tuple[str, str]:
        """s3://bucket/prefix → (bucket, prefix)"""
        path = path.replace("s3://", "").rstrip("/")
        parts = path.split("/", 1)
        bucket = parts[0]
        prefix = parts[1] + "/" if len(parts) > 1 else ""
        return bucket, prefix

    def _full_key(self, file_path: str) -> str:
        """Join the full S3 key"""
        return f"{self._prefix}{file_path}"

    def _s3_scope(self, file_path: str) -> str:
        override = current_s3_scope.get()
        if override:
            return override
        if file_path.startswith("consolidation/"):
            return "consolidation"
        if file_path.startswith("sync/"):
            return "sync"
        if file_path.startswith("usage/"):
            return "usage"
        if file_path.startswith("artifacts/"):
            return "artifacts"
        return "memory"

    def _record(self, file_path: str, op: str, nbytes: int = 0):
        if self._metrics is None:
            return
        self._metrics.record(op, nbytes, scope=self._s3_scope(file_path))

    def _cache(self) -> ReadCache:
        # Tests sometimes construct S3FileStorage via __new__ with only the old attributes.
        cache = self.__dict__.get("_read_cache")
        if cache is None:
            cache = ReadCache()
            self._read_cache = cache
        return cache

    async def put_if_absent(self, file_path: str, data: BinaryIO | str) -> bool:
        """IfNoneMatch='*' atomic create-if-absent.

        EOS verified to support PreconditionFailed; p6 distributed-lock primitive.
        """
        from botocore.exceptions import ClientError

        key = self._full_key(file_path)
        body = data.encode("utf-8") if isinstance(data, str) else (data.read() if hasattr(data, "read") else data)

        def put():
            try:
                resp = self.s3.put_object(
                    Bucket=self._bucket, Key=key, Body=body, ContentLength=len(body), IfNoneMatch="*"
                )
                self._record(file_path, "put", len(body))
                return resp
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") == "PreconditionFailed":
                    self._record(file_path, "put", 0)
                    return None
                raise

        resp = await run_async(put)
        if resp is None:
            self._cache().invalidate(file_path)
            return False
        etag = (resp.get("ETag") or "").strip('"') if isinstance(resp, dict) else ""
        if isinstance(data, str):
            self._cache().put(file_path, etag, len(body), None, data)
        else:
            self._cache().invalidate(file_path)
        return True

    async def read_with_etag(self, file_path: str) -> tuple[str, str]:
        """Content + S3 ETag (p6 merge-write CAS primitive)"""
        key = self._full_key(file_path)

        def get():
            return self.s3.get_object(Bucket=self._bucket, Key=key)

        try:
            resp = await run_async(get)
        except Exception as e:
            # NoSuchKey/404 unified translation (consistent with open())
            code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "NoSuchBucket", "404") or "NoSuchKey" in str(e):
                raise FileNotFoundError(file_path) from e
            raise
        etag = (resp.get("ETag") or "").strip('"')
        content_length = resp.get("ContentLength", 0)
        self._record(file_path, "get", content_length)
        return resp["Body"].read().decode("utf-8"), etag

    async def head_stat(self, file_path: str) -> dict:
        """Object metadata via HEAD (ETag + size + last-modified); no body transfer."""
        key = self._full_key(file_path)

        def head():
            return self.s3.head_object(Bucket=self._bucket, Key=key)

        try:
            resp = await run_async(head)
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
            if code in ("NoSuchKey", "NoSuchBucket", "404") or "NoSuchKey" in str(e):
                raise FileNotFoundError(file_path) from e
            raise
        self._record(file_path, "head", 0)
        return {
            "etag": (resp.get("ETag") or "").strip('"'),
            "size": resp.get("ContentLength"),
            "last_modified": resp.get("LastModified"),
        }

    async def head_etag(self, file_path: str) -> str:
        """ETag only via HEAD (cheap probe for etag-cached readers; no body transfer)"""
        return (await self.head_stat(file_path)).get("etag", "")

    async def read_cached_with_etag(self, file_path: str) -> tuple[str, str]:
        return await _read_cached_with_etag(self, file_path, self._cache())

    async def read_text_cached(self, file_path: str) -> str:
        content, _ = await self.read_cached_with_etag(file_path)
        return content

    async def put_if_match(self, file_path: str, data: str, etag: str) -> tuple[bool, str]:
        """IfMatch=etag optimistic CAS (EOS verified to support PreconditionFailed; p6 merge-write primitive)"""
        from botocore.exceptions import ClientError

        key = self._full_key(file_path)
        body = data.encode("utf-8")

        def put():
            try:
                resp = self.s3.put_object(
                    Bucket=self._bucket, Key=key, Body=body, ContentLength=len(body), IfMatch=etag
                )
                self._record(file_path, "put", len(body))
                return True, (resp.get("ETag") or "").strip('"')
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") == "PreconditionFailed":
                    self._record(file_path, "put", 0)
                    return False, ""
                raise

        ok, new_etag = await run_async(put)
        if ok:
            self._cache().put(file_path, new_etag, len(body), None, data)
        else:
            self._cache().invalidate(file_path)
        return ok, new_etag

    async def store(self, file_path: str, data: BinaryIO | str, overwrite: bool = False) -> str:
        key = self._full_key(file_path)

        if overwrite or not await self.file_exists(file_path):

            def upload():
                if isinstance(data, str):
                    body = data.encode("utf-8")
                    resp = self.s3.put_object(Bucket=self._bucket, Key=key, Body=body, ContentLength=len(body))
                    self._record(file_path, "put", len(body))
                    return (resp or {}).get("ETag")
                if hasattr(data, "read"):
                    try:
                        data.seek(0, os.SEEK_END)
                        nbytes = data.tell()
                    except (AttributeError, OSError, TypeError, ValueError):
                        nbytes = 0
                    finally:
                        data.seek(0)
                    self.s3.upload_fileobj(data, self._bucket, key)
                    self._record(file_path, "put", nbytes)
                else:
                    self.s3.put_object(Bucket=self._bucket, Key=key, Body=data, ContentLength=len(data))
                    self._record(file_path, "put", len(data))
                return None

            etag = await run_async(upload)
            if isinstance(data, str) and etag:
                self._cache().put(file_path, str(etag).strip('"'), len(data.encode("utf-8")), None, data)
            else:
                self._cache().invalidate(file_path)

        return f"s3://{self._bucket}/{key}"

    @asynccontextmanager
    async def open(self, file_path: str, mode: str = "rb") -> AsyncGenerator[FileBufferedReader]:
        key = self._full_key(file_path)

        def get_file():
            import tempfile

            try:
                resp = self.s3.get_object(Bucket=self._bucket, Key=key)
                self._record(file_path, "get", resp.get("ContentLength", 0))
            except self.s3.exceptions.ClientError as e:
                code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
                if code in ("NoSuchKey", "NoSuchBucket", "404"):
                    raise FileNotFoundError(f"s3://{self._bucket}/{key}") from e
                raise
            tmp = tempfile.NamedTemporaryFile(delete=False)
            tmp.write(resp["Body"].read())
            tmp.flush()
            tmp.seek(0)
            return tmp

        file = await run_async(get_file)
        buffered = FileBufferedReader(file, name=f"s3://{self._bucket}/{key}")
        try:
            yield buffered
        finally:
            buffered.close()
            # pland #33: the spooled temp file must not outlive the context —
            # NamedTemporaryFile(delete=False) leaks one file per S3 read otherwise
            # (observed 2026-11-15: sync/consolidation session-export reads filled /tmp
            # with ~22GB of leaked files, exhausting the disk).
            try:
                os.unlink(file.name)
            except OSError:
                pass

    async def file_exists(self, file_path: str) -> bool:
        key = self._full_key(file_path)

        def check():
            try:
                self.s3.head_object(Bucket=self._bucket, Key=key)
                self._record(file_path, "head", 0)
                return True
            except self.s3.exceptions.ClientError:
                return False

        return await run_async(check)

    async def is_file(self, file_path: str) -> bool:
        return await self.file_exists(file_path)

    async def get_size(self, file_path: str) -> int:
        key = self._full_key(file_path)

        def get():
            try:
                resp = self.s3.head_object(Bucket=self._bucket, Key=key)
                content_length = resp["ContentLength"]
                self._record(file_path, "head", 0)
                return content_length
            except self.s3.exceptions.ClientError:
                return 0

        return await run_async(get)

    async def ensure_directory_exists(self, directory_path: str = "") -> None:
        # S3 has no directory concept; prefixes are implicitly created
        pass

    async def copy_file(self, source_file_path: str, destination_file_path: str) -> str:
        src_key = self._full_key(source_file_path)
        dst_key = self._full_key(destination_file_path)

        def copy():
            self.s3.copy_object(
                Bucket=self._bucket,
                CopySource={"Bucket": self._bucket, "Key": src_key},
                Key=dst_key,
            )
            self._record(source_file_path, "copy", 0)
            return f"s3://{self._bucket}/{dst_key}"

        res = await run_async(copy)
        self._cache().invalidate(destination_file_path)
        return res

    async def remove(self, file_path: str) -> None:
        key = self._full_key(file_path)

        def rm():
            self.s3.delete_object(Bucket=self._bucket, Key=key)
            self._record(file_path, "del", 0)

        await run_async(rm)
        self._cache().invalidate(file_path)

    async def list_files(self, directory_path: str, recursive: bool = False) -> list[str]:
        # Join S3 prefix: bucket prefix + directory path
        dir_prefix = self._full_key(directory_path).rstrip("/")
        if dir_prefix:
            dir_prefix += "/"

        def list_objs():
            files = []
            paginator = self.s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self._bucket, Prefix=dir_prefix):
                self._record(directory_path, "list", 0)
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    # Compute path relative to directory_path
                    if dir_prefix and key.startswith(dir_prefix):
                        rel = key[len(dir_prefix) :]
                    elif key.startswith(self._prefix):
                        rel = key[len(self._prefix) :]
                    else:
                        rel = key
                    # In non-recursive mode, skip files in subdirectories
                    if not recursive and "/" in rel:
                        continue
                    if rel:  # skip the directory itself
                        files.append(rel)
            return files

        return await run_async(list_objs)

    async def remove_all(self, root_path: str | None = None) -> None:
        prefix = self._full_key(root_path or "").rstrip("/")

        def rm_all():
            paginator = self.s3.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
                self._record(root_path or "", "list", 0)
                objects = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
                if objects:
                    self.s3.delete_objects(Bucket=self._bucket, Delete={"Objects": objects})
                    self._record(root_path or "", "del", 0)

        await run_async(rm_all)
        self._cache().clear()
