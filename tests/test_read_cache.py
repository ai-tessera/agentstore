"""S3 HEAD-stat + ETag text cache tests (avoid repeated GET bodies for unchanged state/cursors)."""

import types

import pytest
from botocore.exceptions import ClientError

from agentstore.storage.LocalFileStorage import LocalFileStorage
from agentstore.storage.read_cache import ReadCache, read_cached_with_etag, read_text_cached
from agentstore.storage.S3FileStorage import S3FileStorage


class TestReadCache:
    def test_hit_requires_same_etag_and_size(self):
        c = ReadCache()
        c.put("p", "etag1", 3, None, "abc")
        assert c.get("p", {"etag": "etag1", "size": 3}) == ("abc", "etag1")
        assert c.get("p", {"etag": "etag2", "size": 3}) is None
        assert c.get("p", {"etag": "etag1", "size": 4}) is None

    def test_fallback_metadata_when_no_etag(self):
        c = ReadCache()
        c.put("p", "", 3, 100.0, "abc")
        assert c.get("p", {"etag": "", "size": 3, "last_modified": 100.0}) == ("abc", "")
        assert c.get("p", {"etag": "", "size": 3, "last_modified": 101.0}) is None

    def test_lru_and_byte_bounds(self):
        c = ReadCache(max_entries=2, max_bytes=100)
        c.put("a", "1", 1, None, "a")
        c.put("b", "1", 1, None, "b")
        assert c.get("a", {"etag": "1", "size": 1}) is not None
        c.put("c", "1", 1, None, "c")
        assert c.get("b", {"etag": "1", "size": 1}) is None
        assert c.get("a", {"etag": "1", "size": 1}) is not None
        c.invalidate("a")
        assert c.get("a", {"etag": "1", "size": 1}) is None


def test_local_cached_read_head_then_no_get_until_write(tmp_path, monkeypatch):
    st = LocalFileStorage(str(tmp_path))
    calls = {"gets": 0}
    original = st.read_with_etag

    async def counted(path):
        calls["gets"] += 1
        return await original(path)

    monkeypatch.setattr(st, "read_with_etag", counted)

    import asyncio

    asyncio.run(st.store("sync/cursor.json", '{"a": 1}', overwrite=True))
    assert asyncio.run(st.read_text_cached("sync/cursor.json")) == '{"a": 1}'
    assert calls["gets"] == 1
    assert asyncio.run(st.read_text_cached("sync/cursor.json")) == '{"a": 1}'
    assert calls["gets"] == 1  # unchanged stat: no second GET

    # local write invalidates cache; next read fetches new content
    asyncio.run(st.store("sync/cursor.json", '{"a": 2}', overwrite=True))
    assert asyncio.run(st.read_text_cached("sync/cursor.json")) == '{"a": 2}'
    assert calls["gets"] == 2


class TestS3CachedReads:
    @staticmethod
    def _client_error(code):
        return ClientError({"Error": {"Code": code}}, "HeadObject")

    def _storage(self):
        objects = {}
        counters = {"head": 0, "get": 0, "put": 0, "next_etag": 1}

        class FakeS3:
            exceptions = types.SimpleNamespace(ClientError=ClientError)

            def _missing(self):
                return ClientError({"Error": {"Code": "404"}}, "HeadObject")

            def put_object(self, Bucket, Key, Body, ContentLength, IfMatch=None, IfNoneMatch=None):
                key = Key
                if IfMatch is not None:
                    cur = objects.get(key)
                    if cur is None or cur["etag"] != IfMatch:
                        return_error = ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
                        raise return_error
                if IfNoneMatch == "*" and key in objects:
                    raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
                etag = f"e{counters['next_etag']}"
                counters["next_etag"] += 1
                objects[key] = {"content": Body.decode("utf-8"), "etag": etag}
                counters["put"] += 1
                return {"ETag": f'"{etag}"'}

            def head_object(self, Bucket, Key):
                counters["head"] += 1
                cur = objects.get(Key)
                if cur is None:
                    raise self._missing()
                return {
                    "ETag": f'"{cur["etag"]}"',
                    "ContentLength": len(cur["content"].encode("utf-8")),
                    "LastModified": 1000.0,
                }

            def get_object(self, Bucket, Key):
                counters["get"] += 1
                cur = objects.get(Key)
                if cur is None:
                    raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
                body = cur["content"].encode("utf-8")
                return {
                    "ETag": f'"{cur["etag"]}"',
                    "ContentLength": len(body),
                    "Body": types.SimpleNamespace(read=lambda: body),
                }

        metrics_calls = []

        class Metrics:
            def record(self, op, bytes_count=0, scope="memory"):
                metrics_calls.append((op, bytes_count, scope))

        st = S3FileStorage.__new__(S3FileStorage)
        st._bucket = "bucket"
        st._prefix = ""
        st._metrics = Metrics()
        st.s3 = FakeS3()
        st._objects = objects
        st._counters = counters
        st._metrics_calls = metrics_calls
        return st

    @pytest.mark.asyncio
    async def test_unchanged_head_skips_get_and_records_zero_bytes(self):
        st = self._storage()
        await st.store("sync/cursor.json", '{"x": 1}', overwrite=True)
        gets_after_store = st._counters["get"]
        assert await st.read_text_cached("sync/cursor.json") == '{"x": 1}'
        assert st._counters["get"] == gets_after_store  # store populated the cache
        assert await st.read_text_cached("sync/cursor.json") == '{"x": 1}'
        assert st._counters["get"] == gets_after_store
        assert any(op == "head" and nbytes == 0 for op, nbytes, _ in st._metrics_calls)

    @pytest.mark.asyncio
    async def test_external_change_triggers_get_and_refreshes_cache(self):
        st = self._storage()
        st._objects["sync/cursor.json"] = {"content": '{"x": 1}', "etag": "e10"}
        assert await st.read_text_cached("sync/cursor.json") == '{"x": 1}'
        assert st._counters["get"] == 1
        # simulate another device overwriting cursor
        st._objects["sync/cursor.json"] = {"content": '{"x": 2}', "etag": "e11"}
        assert await st.read_text_cached("sync/cursor.json") == '{"x": 2}'
        assert st._counters["get"] == 2
        assert await st.read_text_cached("sync/cursor.json") == '{"x": 2}'
        assert st._counters["get"] == 2

    @pytest.mark.asyncio
    async def test_put_if_match_updates_cache_and_successive_read_has_no_get(self):
        st = self._storage()
        st._objects["consolidation/state.json"] = {"content": '{"v": 1}', "etag": "e10"}
        content, etag = await read_cached_with_etag(st, "consolidation/state.json")
        assert content == '{"v": 1}' and etag == "e10"
        ok, new_etag = await st.put_if_match("consolidation/state.json", '{"v": 2}', etag)
        assert ok and new_etag != etag
        assert await st.read_text_cached("consolidation/state.json") == '{"v": 2}'
        assert st._counters["get"] == 1  # no GET after CAS write

    @pytest.mark.asyncio
    async def test_missing_object_raises_and_invalidates_cache(self):
        st = self._storage()
        st._objects["sync/cursor.json"] = {"content": "{}", "etag": "e10"}
        assert await st.read_text_cached("sync/cursor.json") == "{}"
        st._objects.pop("sync/cursor.json")
        with pytest.raises(FileNotFoundError):
            await read_text_cached(st, "sync/cursor.json")
        st._objects["sync/cursor.json"] = {"content": '{"new":true}', "etag": "e11"}
        assert await read_text_cached(st, "sync/cursor.json") == '{"new":true}'


def test_sync_cursor_uses_cached_read(monkeypatch, tmp_path):
    import asyncio

    from agentstore.llm_client import AgentStoreConfig
    from agentstore.sync_service import SyncService

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(
        f"""
storage: {{backend: local, path: {tmp_path}/data}}
sync: {{enabled: false, directory: {tmp_path}}}
"""
    )
    config = AgentStoreConfig(str(cfg_path))
    st = LocalFileStorage(str(tmp_path / "store"))
    svc = SyncService(config, st, "default")
    calls = {"gets": 0}
    original = st.read_with_etag

    async def counted(path):
        calls["gets"] += 1
        return await original(path)

    monkeypatch.setattr(st, "read_with_etag", counted)

    assert asyncio.run(svc._load_cursor(0)) == {}
    asyncio.run(svc._save_cursor(0, {"ses_1": {"updated": 123}}))
    assert asyncio.run(svc._load_cursor(0)) == {"ses_1": {"updated": 123}}
    assert calls["gets"] == 1
    # cached read returns fresh dict objects (caller mutation must not poison cache)
    first = asyncio.run(svc._load_cursor(0))
    first["ses_1"]["updated"] = 999
    assert asyncio.run(svc._load_cursor(0))["ses_1"]["updated"] == 123


def test_consolidation_state_uses_cached_read(tmp_path, monkeypatch):
    import asyncio

    from agentstore.consolidation_service import ConsolidationService

    st = LocalFileStorage(str(tmp_path))
    svc = ConsolidationService.__new__(ConsolidationService)
    svc._storage = st
    original = st.read_with_etag
    calls = {"gets": 0}

    async def counted(path):
        calls["gets"] += 1
        return await original(path)

    monkeypatch.setattr(st, "read_with_etag", counted)
    asyncio.run(st.store("consolidation/state.json", '{"sessions": {}, "totals": {"runs": 1}}', overwrite=True))
    s1 = asyncio.run(svc._load_state())
    s2 = asyncio.run(svc._load_state())
    assert s1["totals"]["runs"] == 1 and s2["totals"]["runs"] == 1
    assert calls["gets"] == 1
