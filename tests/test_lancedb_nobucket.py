"""lancedb_s3 NoSuchBucket error translation test (top first-install case: renamed bucket, forgot to create it)"""

import pytest

from agentstore.vector_stores import lancedb_s3 as mod


def _boom_connect(uri):
    raise ValueError(
        'Invalid input, Failed to connect to namespace: IO { source: Generic { store: "S3", '
        'source: ListRequest { ... Status { status: 404, body: Some("...<Code>NoSuchBucket</Code>'
        "<Message>The specified bucket does not exist</Message>"
        '<BucketName>example-bucket</BucketName>...") } }) } }'
    )


def test_nosuchbucket_translated(monkeypatch):
    monkeypatch.setattr("lancedb.connect", _boom_connect)
    with pytest.raises(RuntimeError) as exc:
        mod.LanceDBS3(s3_uri="s3://example-bucket/vectors/", collection_name="t")
    msg = str(exc.value)
    assert "example-bucket" in msg
    assert "does not exist" in msg and "create it first" in msg
    assert "storage.s3.bucket" in msg


def test_other_value_error_passthrough(monkeypatch):
    def _other(uri):
        raise ValueError("some other lance error")

    monkeypatch.setattr("lancedb.connect", _other)
    with pytest.raises(ValueError, match="some other lance error"):
        mod.LanceDBS3(s3_uri="s3://b/v/", collection_name="t")
