"""doctor S3 check single-source-of-truth test: config.yaml literals take priority (fix hardcoded bucket name + exports fake endpoint)"""

from agentstore_cli.commands import doctor


def _write_cfg(tmp_path, body):
    p = tmp_path / "config.yaml"
    p.write_text(body)
    return str(p)


CFG_LITERAL = """
storage:
  backend: s3
  s3:
    endpoint_url: http://localhost:9000
    bucket: example-bucket
    region: us-east-1
    access_key: minioadmin
    secret_key: miniosecret
"""

CFG_PLACEHOLDER = """
storage:
  backend: s3
  s3:
    endpoint_url: ${S3_ENDPOINT}
    bucket: ${MY_BUCKET}
    access_key: ${VECTOR_ACCESS_KEY}
    secret_key: ${VECTOR_SECRET_KEY}
"""


def test_literal_config_wins_over_exports(tmp_path):
    """config literals take priority — old EOS residue in exports no longer shadows (reproduction of user environment)"""
    cfg = _write_cfg(tmp_path, CFG_LITERAL)
    env = {
        "S3_ENDPOINT": "https://eos-jinan-1.cmecloud.cn",
        "VECTOR_ACCESS_KEY": "OLD-EOS-AK",
        "VECTOR_SECRET_KEY": "OLD-EOS-SK",
        "VECTOR_REGION": "jinan1",
    }
    st = doctor._s3_settings(cfg, env)
    assert st["bucket"] == "example-bucket"
    assert st["endpoint"] == "http://localhost:9000"
    assert st["ak"] == "minioadmin"
    assert st["region"] == "us-east-1"


def test_placeholder_resolved_from_env(tmp_path):
    cfg = _write_cfg(tmp_path, CFG_PLACEHOLDER)
    env = {"S3_ENDPOINT": "http://minio:9000", "MY_BUCKET": "b1", "VECTOR_ACCESS_KEY": "AK", "VECTOR_SECRET_KEY": "SK"}
    st = doctor._s3_settings(cfg, env)
    assert st["bucket"] == "b1"
    assert st["endpoint"] == "http://minio:9000"
    assert st["ak"] == "AK"


def test_missing_config_falls_back_to_env(tmp_path):
    st = doctor._s3_settings(str(tmp_path / "nope.yaml"), {"S3_ENDPOINT": "http://x:9000", "VECTOR_ACCESS_KEY": "AK"})
    assert st["endpoint"] == "http://x:9000"
    assert st["ak"] == "AK"
    assert st["bucket"] == ""


def test_s3_check_uses_config_bucket(tmp_path, monkeypatch):
    """End-to-end: bucket name received by head_bucket comes from config (no longer hardcoded)"""
    cfg = _write_cfg(tmp_path, CFG_LITERAL)
    called = {}

    class _FakeS3:
        def head_bucket(self, Bucket):
            called["bucket"] = Bucket

    import boto3

    monkeypatch.setattr(boto3, "client", lambda *a, **kw: _FakeS3())
    result = doctor._s3_check(cfg, {})
    assert called["bucket"] == "example-bucket"
    assert result["ok"] is True
    assert "example-bucket" in result["name"]


def test_s3_check_local_backend(tmp_path):
    cfg = _write_cfg(tmp_path, "storage:\n  backend: local\n  path: /tmp/x\n")
    result = doctor._s3_check(cfg, {})
    assert result["ok"] is True
    assert "local" in result["detail"]
