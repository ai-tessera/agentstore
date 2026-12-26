"""Forked from cognee/infrastructure/files/storage/storage.py (Apache 2.0)"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import BinaryIO, Protocol

from .FileBufferedReader import FileBufferedReader


class Storage(Protocol):
    storage_path: str

    """
    Abstract interface for storage operations.
    """

    async def file_exists(self, file_path: str) -> bool:
        """
        Check if a specified file exists in the storage.
        """

    async def is_file(self, file_path: str) -> bool:
        """
        Check if a specified file is a regular file.
        """

    async def get_size(self, file_path: str) -> int:
        """
        Get the size of a specified file in bytes.
        """

    async def store(self, file_path: str, data: BinaryIO | str, overwrite: bool):
        """Store data at the given file path."""

    async def put_if_absent(self, file_path: str, data: BinaryIO | str) -> bool:
        """
        Atomically create the file only if it does not exist (AgentStore extension, p6 distributed-lock primitive).
        Returns True if written, False if the path already exists.
        """

    async def read_with_etag(self, file_path: str) -> tuple[str, str]:
        """
        Read text content with a concurrency token (S3 ETag / local mtime pseudo-etag).
        Raises FileNotFoundError if absent.
        """

    async def head_etag(self, file_path: str) -> str:
        """
        Concurrency token only (no body): cheap HEAD probe for etag-based caching.
        Raises FileNotFoundError if absent.
        """

    async def head_stat(self, file_path: str) -> dict:
        """
        Object metadata only (HEAD-style stat: etag/size/last_modified), no body transfer.
        Raises FileNotFoundError if absent.
        """

    async def read_cached_with_etag(self, file_path: str) -> tuple[str, str]:
        """
        Read text + etag using a HEAD-stat validated cache (GET only on first read/change).
        """

    async def read_text_cached(self, file_path: str) -> str:
        """
        Read text using a HEAD-stat validated cache.
        """

    async def put_if_match(self, file_path: str, data: str, etag: str) -> tuple[bool, str]:
        """
        Optimistic CAS write: write only if current etag matches (AgentStore extension, p6 merge-write primitive).
        Returns (success, new_etag).
        """

    @asynccontextmanager
    def open(self, file_path: str, mode: str = "r") -> AsyncGenerator[FileBufferedReader]:
        """
        Retrieve file from the specified file path.
        """

    async def copy_file(self, source_file_path: str, destination_file_path: str) -> str:
        """
        Copy a file from a source path to a destination path.
        """

    async def ensure_directory_exists(self, directory_path: str = "") -> None:
        """
        Ensure that the specified directory exists, creating it if necessary.
        """

    async def remove(self, file_path: str) -> None:
        """
        Remove the storage at the specified file path.
        """

    async def list_files(self, directory_path: str, recursive: bool = False) -> list[str]:
        """
        List all files in the specified directory.
        """

    async def remove_all(self, root_path: str | None = None) -> None:
        """
        Remove an entire directory tree at the specified path.
        """
