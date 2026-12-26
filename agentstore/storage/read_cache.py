"""Small immutable-text read cache keyed by object-store metadata (HEAD/ETag).

The cache is deliberately limited to small JSON/text objects (sync cursors,
consolidation/usage state). Large blobs are not cached. Every lookup validates
the stored metadata with HEAD first; only when the object changed is the body
fetched again with GET.
"""

from __future__ import annotations

import threading
from collections import OrderedDict


class ReadCache:
    """Bounded LRU cache of object text keyed by path + stat fingerprint."""

    def __init__(self, max_entries: int = 256, max_bytes: int = 16 * 1024 * 1024):
        self._max_entries = max(1, int(max_entries))
        self._max_bytes = max(1, int(max_bytes))
        self._entries: OrderedDict[str, dict] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    @staticmethod
    def _matches(stat: dict, entry: dict) -> bool:
        st_etag = str(stat.get("etag") or "")
        en_etag = str(entry.get("etag") or "")
        if st_etag and en_etag:
            if st_etag != en_etag:
                return False
            st_size = stat.get("size")
            en_size = entry.get("size")
            if st_size is not None and en_size is not None and int(st_size) != int(en_size):
                return False
            return True
        if st_etag or en_etag:
            return st_etag == en_etag
        # Backends without ETag: compare last-modified + size (e.g. local mtime fallback).
        st_size = stat.get("size")
        en_size = entry.get("size")
        if st_size is not None and en_size is not None and int(st_size) != int(en_size):
            return False
        return stat.get("last_modified") == entry.get("last_modified")

    def get(self, path: str, stat: dict) -> tuple[str, str] | None:
        with self._lock:
            entry = self._entries.get(path)
            if entry is None:
                return None
            if not self._matches(stat, entry):
                return None
            self._entries.move_to_end(path)
            return entry["content"], entry.get("etag") or str(stat.get("etag") or "")

    def put(self, path: str, etag: str, size: int, last_modified, content: str) -> None:
        nbytes = len(content.encode("utf-8"))
        if nbytes > self._max_bytes:
            self.invalidate(path)
            return
        with self._lock:
            old = self._entries.pop(path, None)
            if old is not None:
                self._bytes -= old["bytes"]
            self._entries[path] = {
                "etag": etag or "",
                "size": int(size) if size is not None else nbytes,
                "last_modified": last_modified,
                "content": content,
                "bytes": nbytes,
            }
            self._bytes += nbytes
            while len(self._entries) > self._max_entries or self._bytes > self._max_bytes:
                _old_path, old = self._entries.popitem(last=False)
                self._bytes -= old["bytes"]

    def invalidate(self, path: str) -> None:
        with self._lock:
            old = self._entries.pop(path, None)
            if old is not None:
                self._bytes -= old["bytes"]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0


async def _read_cached_with_etag(storage, file_path: str, cache: ReadCache) -> tuple[str, str]:
    """HEAD-validate cached text; GET only on first read or ETag/size change."""
    try:
        head_stat = getattr(storage, "head_stat", None)
        if callable(head_stat):
            stat = await head_stat(file_path)
        else:
            stat = {"etag": await storage.head_etag(file_path), "size": None, "last_modified": None}
    except FileNotFoundError:
        cache.invalidate(file_path)
        raise
    hit = cache.get(file_path, stat)
    if hit is not None:
        return hit
    content, etag = await storage.read_with_etag(file_path)
    size = len(content.encode("utf-8"))
    head_etag = str(stat.get("etag") or "")
    entry_etag = etag or head_etag
    last_modified = stat.get("last_modified") if (not head_etag or head_etag == entry_etag) else None
    cache.put(file_path, entry_etag, size, last_modified, content)
    return content, entry_etag


async def read_cached_with_etag(storage, file_path: str) -> tuple[str, str]:
    """Read text + etag using storage's cache when available; fallback preserves fake/local storages."""
    method = getattr(storage, "read_cached_with_etag", None)
    if callable(method):
        return await method(file_path)
    return await storage.read_with_etag(file_path)


async def read_text_cached(storage, file_path: str) -> str:
    """Read text using storage's stat+ETag cache when available; fallback to open()."""
    method = getattr(storage, "read_text_cached", None)
    if callable(method):
        return await method(file_path)
    async with storage.open(file_path) as f:
        return f.read().decode("utf-8")
