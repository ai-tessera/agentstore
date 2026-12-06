"""pland #33 regression: temp files from S3 reads and CLI import must not leak.

2026-11-15 incident: S3FileStorage.open() used NamedTemporaryFile(delete=False)
and never unlinked; periodic sync/consolidation session-export reads leaked
~73MB files into /tmp until the disk filled (92G, ENOSPC). Same anti-pattern
existed in agentstore_cli.main._do_import.
"""

import glob
import io
import os
import tempfile
import types

import pytest

from agentstore.storage.S3FileStorage import S3FileStorage
from agentstore_cli.main import _do_import


class _FakeS3:
    """Minimal stand-in for the boto3 S3 client used by S3FileStorage.open."""

    class exceptions:  # noqa: D401 - namespace mimicry
        ClientError = Exception

    def get_object(self, Bucket, Key):  # noqa: N803 - boto3 signature
        return {"Body": io.BytesIO(b"payload")}


def _make_storage() -> S3FileStorage:
    s = S3FileStorage.__new__(S3FileStorage)
    s._bucket = "bucket"
    s._prefix = "pfx/"
    s.storage_path = "s3://bucket/pfx"
    s.s3 = _FakeS3()
    return s


@pytest.mark.asyncio
async def test_s3_open_unlinks_temp_file(monkeypatch):
    """The spooled temp file exists inside the context and is gone after it."""
    created = []
    real_ntf = tempfile.NamedTemporaryFile

    def recording_ntf(*args, **kwargs):
        f = real_ntf(*args, **kwargs)
        created.append(f.name)
        return f

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", recording_ntf)

    storage = _make_storage()
    async with storage.open("some/export.json") as reader:
        assert reader.read() == b"payload"
        assert len(created) == 1
        assert os.path.exists(created[0])
    assert not os.path.exists(created[0])


def test_do_import_unlinks_temp_file(monkeypatch, tmp_path):
    """_do_import must remove the temp export on success AND on failure."""
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return types.SimpleNamespace(stdout="ok", stderr="", returncode=0)

    import subprocess

    monkeypatch.setattr(subprocess, "run", fake_run)
    # hermetic: resolve_agent_cli shells out to shutil.which("opencode"/"zl"), which
    # only exists on dev machines; without this the test env-dependently Exit(1)s
    monkeypatch.setattr("agentstore.sync_service.resolve_agent_cli", lambda _src: "opencode")
    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "tmp*.json")))
    _do_import(None, "ses_x", {"messages": []}, str(tmp_path))
    after = set(glob.glob(os.path.join(tempfile.gettempdir(), "tmp*.json")))
    assert after - before == set()
    assert calls and calls[0][0:2] == ["opencode", "import"]


def test_do_import_unlinks_temp_file_on_failure(monkeypatch, tmp_path):
    import subprocess

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: types.SimpleNamespace(stdout="", stderr="boom", returncode=1),
    )
    # hermetic: see test_do_import_unlinks_temp_file; otherwise this test passes
    # vacuously (Exit before the temp file is even created) on machines without a CLI
    monkeypatch.setattr("agentstore.sync_service.resolve_agent_cli", lambda _src: "opencode")
    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "tmp*.json")))
    with pytest.raises(Exception):
        _do_import(None, "ses_x", {"messages": []}, str(tmp_path))
    after = set(glob.glob(os.path.join(tempfile.gettempdir(), "tmp*.json")))
    assert after - before == set()
