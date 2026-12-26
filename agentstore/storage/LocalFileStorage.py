"""Forked from cognee/infrastructure/files/storage/LocalFileStorage.py (Apache 2.0)"""

import os
import shutil
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlparse

from .FileBufferedReader import FileBufferedReader
from .read_cache import ReadCache, _read_cached_with_etag
from .storage import Storage


def get_parsed_path(file_path: str) -> str:
    if "://" in file_path:
        parsed_url = urlparse(file_path)
        if parsed_url.scheme == "file":
            if os.name == "nt":
                parsed_path = parsed_url.path
                if (
                    parsed_url.netloc
                    and len(parsed_url.netloc) == 2
                    and parsed_url.netloc[1] == ":"
                    and parsed_url.netloc[0].isalpha()
                ):
                    parsed_path = parsed_url.netloc + parsed_path
                elif parsed_url.netloc:
                    parsed_path = f"//{parsed_url.netloc}{parsed_path}"
                if parsed_path.startswith("/") and len(parsed_path) > 2 and parsed_path[2] == ":":
                    parsed_path = parsed_path[1:]
                elif parsed_path.startswith("///"):
                    parsed_path = parsed_path[1:]
            else:
                parsed_path = parsed_url.path
        else:
            parsed_path = parsed_url.path
            if os.name == "nt" and parsed_path.startswith("/") and len(parsed_path) > 1 and parsed_path[2] == ":":
                parsed_path = parsed_path[1:]
        return os.path.normpath(parsed_path)
    else:
        return os.path.normpath(file_path)


WRITE_CHUNK_SIZE = 4 * 1024 * 1024


class LocalFileStorage(Storage):
    """Manage local file storage operations on the filesystem."""

    def __init__(self, storage_path: str) -> None:
        self.storage_path = storage_path
        self._read_cache = ReadCache()

    def _storage_root(self) -> str:
        return os.path.realpath(os.path.expanduser(get_parsed_path(self.storage_path)))

    def _resolve_storage_path(self, file_path: str | Path | None = "") -> Path:
        root_path = self._storage_root()
        if file_path is None or not str(file_path).strip():
            return Path(root_path)

        parsed_path = os.path.expanduser(get_parsed_path(str(file_path)))
        candidate = parsed_path if os.path.isabs(parsed_path) else os.path.join(root_path, parsed_path)
        full_file_path = os.path.realpath(candidate)

        if full_file_path == root_path:
            return Path(root_path)
        if not full_file_path.startswith(root_path.rstrip(os.sep) + os.sep):
            raise ValueError("File path is outside the configured storage root.")

        return Path(full_file_path)

    def _cache(self) -> ReadCache:
        cache = self.__dict__.get("_read_cache")
        if cache is None:
            cache = ReadCache()
            self._read_cache = cache
        return cache

    async def put_if_absent(self, file_path: str, data: BinaryIO | str) -> bool:
        """O_EXCL atomic create (truly atomic on POSIX local fs; p6 distributed-lock primitive)"""
        full_file_path = self._resolve_storage_path(file_path)
        full_file_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(full_file_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            self._cache().invalidate(file_path)
            return False
        with os.fdopen(fd, "wb") as f:
            if isinstance(data, str):
                f.write(data.encode("utf-8"))
            else:
                f.write(data.read() if hasattr(data, "read") else data)
        self._cache().invalidate(file_path)
        return True

    async def read_with_etag(self, file_path: str) -> tuple[str, str]:
        """Content + mtime_ns pseudo-etag (local backend = single-device dev mode, sufficient)"""
        full_file_path = self._resolve_storage_path(file_path)
        if not full_file_path.exists():
            raise FileNotFoundError(file_path)
        content = full_file_path.read_text(encoding="utf-8")
        return content, str(full_file_path.stat().st_mtime_ns)

    async def head_stat(self, file_path: str) -> dict:
        """File metadata (mtime_ns pseudo-etag + size + mtime) without reading the body."""
        full_file_path = self._resolve_storage_path(file_path)
        if not full_file_path.exists():
            raise FileNotFoundError(file_path)
        st = full_file_path.stat()
        return {"etag": str(st.st_mtime_ns), "size": st.st_size, "last_modified": st.st_mtime}

    async def head_etag(self, file_path: str) -> str:
        """mtime_ns pseudo-etag only (consistent token with read_with_etag, no body read)"""
        return (await self.head_stat(file_path)).get("etag", "")

    async def read_cached_with_etag(self, file_path: str) -> tuple[str, str]:
        return await _read_cached_with_etag(self, file_path, self._cache())

    async def read_text_cached(self, file_path: str) -> str:
        content, _ = await self.read_cached_with_etag(file_path)
        return content

    async def put_if_match(self, file_path: str, data: str, etag: str) -> tuple[bool, str]:
        """mtime_ns comparison pseudo-CAS (no real local concurrency; S3 backend uses real ETags)"""
        full_file_path = self._resolve_storage_path(file_path)
        if not full_file_path.exists():
            self._cache().invalidate(file_path)
            return False, ""
        cur_etag = str(full_file_path.stat().st_mtime_ns)
        if cur_etag != etag:
            self._cache().invalidate(file_path)
            return False, cur_etag
        full_file_path.write_text(data, encoding="utf-8")
        etag = str(full_file_path.stat().st_mtime_ns)
        self._cache().put(file_path, etag, len(data.encode("utf-8")), None, data)
        return True, etag

    async def store(self, file_path: str, data: BinaryIO | str, overwrite: bool = False) -> str:
        full_file_path = self._resolve_storage_path(file_path)
        file_dir_path = full_file_path.parent

        await self.ensure_directory_exists(file_dir_path)

        if overwrite or not full_file_path.exists():
            temp_file_path = full_file_path.with_name(f".{full_file_path.name}.{os.getpid()}.tmp")
            try:
                if isinstance(data, str):
                    with open(temp_file_path, mode="w", encoding="utf-8", newline="\n") as file:
                        file.write(data)
                else:
                    with open(temp_file_path, mode="wb") as file:
                        if hasattr(data, "read"):
                            data.seek(0)
                            while chunk := data.read(WRITE_CHUNK_SIZE):
                                file.write(chunk)
                        else:
                            file.write(data)
                try:
                    os.replace(temp_file_path, full_file_path)
                except PermissionError:
                    with (
                        open(temp_file_path, mode="rb") as written,
                        open(full_file_path, mode="wb") as target,
                    ):
                        while chunk := written.read(WRITE_CHUNK_SIZE):
                            target.write(chunk)
            finally:
                try:
                    os.unlink(temp_file_path)
                except OSError:
                    pass
            self._cache().invalidate(file_path)

        return Path(full_file_path).as_uri()

    @asynccontextmanager
    async def open(self, file_path: str, mode: str = "rb", *args, **kwargs) -> AsyncGenerator[FileBufferedReader]:
        parsed_storage_path = Path(self._storage_root())
        full_file_path = self._resolve_storage_path(file_path)

        if not full_file_path.exists():
            if parsed_storage_path.exists():
                available_files = []
                try:
                    available_files = os.listdir(parsed_storage_path)
                except (OSError, PermissionError):
                    available_files = ["<unable to list directory>"]
                raise FileNotFoundError(
                    f"File not found: '{full_file_path}'\n"
                    f"Storage path: '{parsed_storage_path}'\n"
                    f"Requested file: '{file_path}'\n"
                    f"Available files: {available_files[:10]}..."
                )
            else:
                raise FileNotFoundError(
                    f"Storage directory does not exist: '{parsed_storage_path}'\nRequested file: '{file_path}'"
                )

        with open(full_file_path, mode, *args, **kwargs) as file:
            file = FileBufferedReader(file, name=Path(full_file_path).as_uri())
            try:
                yield file
            finally:
                file.close()

    async def file_exists(self, file_path: str) -> bool:
        return self._resolve_storage_path(file_path).exists()

    async def is_file(self, file_path: str) -> bool:
        return self._resolve_storage_path(file_path).is_file()

    async def get_size(self, file_path: str) -> int:
        full_file_path = self._resolve_storage_path(file_path)
        return full_file_path.stat().st_size if full_file_path.exists() else 0

    async def ensure_directory_exists(self, directory_path: str | Path = "") -> None:
        full_directory_path = self._resolve_storage_path(directory_path)
        if not full_directory_path.exists():
            os.makedirs(full_directory_path, exist_ok=True)

    async def copy_file(self, source_file_path: str, destination_file_path: str) -> str:
        source_path = self._resolve_storage_path(source_file_path)
        destination_path = self._resolve_storage_path(destination_file_path)
        await self.ensure_directory_exists(destination_path.parent)
        result = str(shutil.copy2(source_path, destination_path))
        self._cache().invalidate(destination_file_path)
        return result

    async def remove(self, file_path: str) -> None:
        full_file_path = self._resolve_storage_path(file_path)
        if full_file_path.exists():
            full_file_path.unlink()
        self._cache().invalidate(file_path)

    async def list_files(self, directory_path: str, recursive: bool = False) -> list[str]:
        parsed_storage_path = Path(self._storage_root())
        directory_pathlib = self._resolve_storage_path(directory_path)

        if not directory_pathlib.exists() or not directory_pathlib.is_dir():
            return []

        files = []
        if recursive:
            for file_path in directory_pathlib.rglob("*"):
                if file_path.is_file():
                    relative_path = str(file_path.relative_to(parsed_storage_path))
                    files.append(relative_path.replace(os.sep, "/"))
        else:
            for file_path in directory_pathlib.iterdir():
                if file_path.is_file():
                    relative_path = str(file_path.relative_to(parsed_storage_path))
                    files.append(relative_path.replace(os.sep, "/"))

        return files

    async def remove_all(self, root_path: str | None = None) -> None:
        resolved_root_path = self._resolve_storage_path(root_path)
        try:
            shutil.rmtree(resolved_root_path)
        except FileNotFoundError:
            pass
        self._cache().clear()
