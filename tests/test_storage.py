"""Storage layer unit tests"""

import pytest

from agentstore.storage.factory import get_file_storage


@pytest.fixture
def local_storage(tmp_path):
    """Local storage fixture"""
    return get_file_storage(str(tmp_path / "test_storage"), backend="local")


class TestLocalStorage:
    """Local file storage tests"""

    @pytest.mark.asyncio
    async def test_store_and_read(self, local_storage):
        """Write + read consistency"""
        path = await local_storage.store("test/hello.txt", "你好 AgentStore", overwrite=True)
        assert "hello.txt" in path

        async with local_storage.open("test/hello.txt") as f:
            content = f.read().decode("utf-8")
            assert content == "你好 AgentStore"

    @pytest.mark.asyncio
    async def test_file_exists(self, local_storage):
        """Existence check"""
        await local_storage.store("test/exists.txt", "data", overwrite=True)
        assert await local_storage.file_exists("test/exists.txt")
        assert not await local_storage.file_exists("test/not_exists.txt")

    @pytest.mark.asyncio
    async def test_list_files(self, local_storage):
        """List files"""
        await local_storage.store("recall/s1/m1.txt", "msg1", overwrite=True)
        await local_storage.store("recall/s1/m2.txt", "msg2", overwrite=True)
        await local_storage.store("recall/s2/m1.txt", "msg3", overwrite=True)

        files = await local_storage.list_files("recall/s1")
        assert len(files) == 2

        all_files = await local_storage.list_files("recall", recursive=True)
        assert len(all_files) == 3

    @pytest.mark.asyncio
    async def test_remove(self, local_storage):
        """Delete file"""
        await local_storage.store("test/del.txt", "data", overwrite=True)
        assert await local_storage.file_exists("test/del.txt")
        await local_storage.remove("test/del.txt")
        assert not await local_storage.file_exists("test/del.txt")

    @pytest.mark.asyncio
    async def test_remove_all(self, local_storage):
        """Delete directory tree"""
        await local_storage.store("a/b/c.txt", "data", overwrite=True)
        await local_storage.remove_all("a")
        assert not await local_storage.file_exists("a/b/c.txt")

    @pytest.mark.asyncio
    async def test_get_size(self, local_storage):
        """Get file size"""
        content = "x" * 1024
        await local_storage.store("test/size.txt", content, overwrite=True)
        size = await local_storage.get_size("test/size.txt")
        assert size == 1024

    @pytest.mark.asyncio
    async def test_path_traversal_blocked(self, local_storage):
        """Path traversal protection"""
        with pytest.raises(ValueError):
            await local_storage.store("../../etc/passwd", "hack", overwrite=True)


class TestS3FileStorageConfig:
    """S3 client construction: stale idle keep-alive connections behind NAT must fail fast
    (regression: 60s default read timeout stalled past the 30s CLI timeout -> spurious
    'Request timeout' on a healthy service)."""

    def test_client_timeouts_configured(self):
        from agentstore.storage.S3FileStorage import S3FileStorage

        st = S3FileStorage(
            "s3://bucket/prefix",
            endpoint_url="http://localhost:9000",
            region="us-east-1",
            access_key="ak",
            secret_key="sk",
        )
        cfg = st.s3.meta.config
        assert cfg.connect_timeout == 10
        assert cfg.read_timeout == 15
