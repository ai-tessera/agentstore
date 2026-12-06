"""Embedder identity metadata (vectors/_meta.json) tests

Table creation write / legacy table backfill / dimension match / dimension mismatch warning / model change warning
"""

import json
import logging

from agentstore.vector_stores.lancedb_s3 import LanceDBS3


class FakeS3Client:
    """In-memory S3 client (only supports put/get needed by these tests)"""

    def __init__(self, initial=None):
        self.store = dict(initial or {})
        self.puts = []

    def put_object(self, Bucket, Key, Body, ContentLength=None):
        self.store[(Bucket, Key)] = Body
        self.puts.append((Bucket, Key, Body))

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.store:
            raise _FakeClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

        class _Body:
            def __init__(self, b):
                self._b = b

            def read(self):
                return self._b

        return {"Body": _Body(self.store[(Bucket, Key)])}


class _FakeClientError(Exception):
    """Simulates botocore ClientError (carries .response)"""

    def __init__(self, response, operation):
        super().__init__(str(response), operation)
        self.response = response


FakeS3Client.exceptions = type("exceptions", (), {"ClientError": _FakeClientError})


def _make_provider(monkeypatch, fake_s3, dims=1024, model="intfloat/multilingual-e5-large"):
    """Constructs a LanceDBS3 instance (skips lancedb connect and table creation)"""
    monkeypatch.setattr(LanceDBS3, "_s3_client", lambda self: fake_s3)
    p = LanceDBS3.__new__(LanceDBS3)
    p.s3_uri = "s3://test-bucket/vectors/"
    p.collection_name = "mem0"
    p.embedding_model_dims = dims
    p.embedder_model = model
    return p


class TestMetaWriteOnCreate:
    def test_create_writes_meta(self, monkeypatch):
        s3 = FakeS3Client()
        p = _make_provider(monkeypatch, s3)
        p._sync_embedder_meta(created=True)
        body = s3.store[("test-bucket", "vectors/_meta.json")]
        meta = json.loads(body.decode())
        assert meta["embedder_model"] == "intfloat/multilingual-e5-large"
        assert meta["embedding_dims"] == 1024
        assert "created_at" in meta


class TestMetaBackfill:
    def test_backfill_when_missing(self, monkeypatch, caplog):
        s3 = FakeS3Client()
        p = _make_provider(monkeypatch, s3)
        with caplog.at_level(logging.INFO):
            p._sync_embedder_meta(created=False)
        body = s3.store[("test-bucket", "vectors/_meta.json")]
        meta = json.loads(body.decode())
        assert meta["backfilled"] is True
        assert meta["embedding_dims"] == 1024
        assert "backfilled" in caplog.text


class TestMetaValidation:
    def _existing(self, model, dims):
        return {
            ("test-bucket", "vectors/_meta.json"): json.dumps(
                {"embedder_model": model, "embedding_dims": dims}
            ).encode()
        }

    def test_match_no_warning(self, monkeypatch, caplog):
        s3 = FakeS3Client(self._existing("intfloat/multilingual-e5-large", 1024))
        p = _make_provider(monkeypatch, s3)
        with caplog.at_level(logging.WARNING):
            p._sync_embedder_meta(created=False)
        assert "dims mismatch" not in caplog.text and "model changed" not in caplog.text

    def test_dims_mismatch_warns(self, monkeypatch, caplog):
        s3 = FakeS3Client(self._existing("qwen3-embedding:4b", 2560))
        p = _make_provider(monkeypatch, s3, dims=1024, model="intfloat/multilingual-e5-large")
        with caplog.at_level(logging.WARNING):
            p._sync_embedder_meta(created=False)
        assert "dims mismatch" in caplog.text
        assert "2560" in caplog.text and "1024" in caplog.text

    def test_model_change_same_dims_warns(self, monkeypatch, caplog):
        s3 = FakeS3Client(self._existing("bge-large-en-v1.5", 1024))
        p = _make_provider(monkeypatch, s3, dims=1024, model="intfloat/multilingual-e5-large")
        with caplog.at_level(logging.WARNING):
            p._sync_embedder_meta(created=False)
        assert "model changed" in caplog.text

    def test_meta_bucket_key_parse(self, monkeypatch):
        p = _make_provider(monkeypatch, FakeS3Client())
        assert p._meta_bucket_key() == ("test-bucket", "vectors/_meta.json")
