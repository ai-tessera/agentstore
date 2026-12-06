"""Local vector mirror (#4) tests: per-version staging sync, atomic flip, hardlink
delta, GC, over-cap fallback, crash-mid-sync rebuild, adopt-after-lock, metrics.

End-to-end coverage uses real lancedb local tables: a tmp dir acts as the remote
dataset (its bytes served via FakeS3), the mirror copies it, and the flipped local
table is opened and queried -- proving the mirror is a functional table, not just a
file copy.
"""

import io
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

from agentstore.vector_stores.lancedb_mirror import _COMPLETE, LanceMirror

DIMS = 4  # tiny vectors keep the fixture cheap; mirror logic is dims-agnostic


class FakeS3:
    """In-memory object store: paginated listing + streaming body."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.get_calls: list[str] = []

    def get_paginator(self, _op):
        return self

    def paginate(self, Bucket, Prefix):
        items = [
            {"Key": k, "Size": len(v), "ETag": "deadbeef"}
            for k, v in sorted(self.objects.items())
            if k.startswith(Prefix)
        ]
        return [{"Contents": items}] if items else [{}]

    def get_object(self, Bucket, Key):
        self.get_calls.append(Key)
        return {"Body": io.BytesIO(self.objects[Key])}


def _make_remote_table(remote_root: Path, table: str, rows: int = 3):
    import lancedb
    import pyarrow as pa

    db = lancedb.connect(str(remote_root))
    schema = pa.schema([("id", pa.string()), ("vector", pa.list_(pa.float32(), DIMS)), ("payload_json", pa.string())])
    t = db.create_table(table, schema=schema)
    t.add([{"id": f"id{i}", "vector": [float(i)] * DIMS, "payload_json": f'{{"n": {i}}}'} for i in range(rows)])
    t.checkout_latest()
    return t


def _load_remote(fake: FakeS3, remote_root: Path, prefix: str, table: str):
    """Snapshot the local table dir into the fake bucket under <prefix><table>.lance/"""
    fake.objects.clear()
    src = remote_root / f"{table}.lance"
    for p in src.rglob("*"):
        if p.is_file():
            rel = p.relative_to(src).as_posix()
            fake.objects[f"{prefix}/{table}.lance/{rel}"] = p.read_bytes()


def _mirror(tmp_path, fake, table="mem0", **kw):
    return LanceMirror(root=str(tmp_path / "m"), bucket="bkt", prefix="vectors", table=table, s3_client=fake, **kw)


def test_initial_sync_and_local_open(tmp_path):
    fake = FakeS3()
    t = _make_remote_table(tmp_path / "remote", "mem0")
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    m = _mirror(tmp_path, fake)

    ds = m.ensure(t.version)

    assert ds is not None and ds.exists()
    assert (m._staging_dir(t.version) / _COMPLETE).exists()
    assert (tmp_path / "m" / "bkt" / "current").resolve() == m._staging_dir(t.version).resolve()
    # The flipped copy is a functional table: local open + row count + vector search
    import lancedb

    lt = lancedb.connect(str(m.current_root())).open_table("mem0")
    assert lt.count_rows() == 3
    hits = lt.search([0.0] * DIMS).limit(1).to_list()
    assert hits and hits[0]["id"].startswith("id")


def test_no_redownload_same_version(tmp_path):
    fake = FakeS3()
    t = _make_remote_table(tmp_path / "remote", "mem0")
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    m = _mirror(tmp_path, fake)
    assert m.ensure(t.version) is not None
    calls_after_first = len(fake.get_calls)

    assert m.ensure(t.version) is not None
    assert len(fake.get_calls) == calls_after_first  # equal version -> zero downloads


def test_delta_sync_hardlinks_unchanged(tmp_path):
    fake = FakeS3()
    t = _make_remote_table(tmp_path / "remote", "mem0")
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    m = _mirror(tmp_path, fake)
    assert m.ensure(t.version) is not None
    fake.get_calls.clear()

    # Remote write advances the version with a new fragment; unchanged files stay
    v1 = t.version
    t.add([{"id": "id9", "vector": [9.0] * DIMS, "payload_json": '{"n": 9}'}])
    t.checkout_latest()
    v2 = t.version
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    assert m.ensure(v2) is not None

    # Delta: only new/changed objects downloaded (new fragment + new manifest), not
    # the old fragment files
    old_fragments = [k for k in fake.objects if "/data/" in k]
    downloaded = set(fake.get_calls)
    assert any(k not in downloaded for k in old_fragments), "all fragments re-downloaded"
    # Hardlink: unchanged file shares an inode with the previous version dir
    v1_dir = m._staging_dir(v1)
    v2_dir = m._staging_dir(v2)
    for rel in fake.objects:
        rel_path = rel.split("/mem0.lance/", 1)[1]
        p1, p2 = v1_dir / "mem0.lance" / rel_path, v2_dir / "mem0.lance" / rel_path
        if p1.exists() and p2.exists() and rel not in downloaded:
            assert os.stat(p1).st_ino == os.stat(p2).st_ino, "unchanged file not hardlinked"
    # Local copy sees the new row
    import lancedb

    lt = lancedb.connect(str(m.current_root())).open_table("mem0")
    assert lt.count_rows() == 4


def test_gc_keeps_two_versions(tmp_path):
    fake = FakeS3()
    t = _make_remote_table(tmp_path / "remote", "mem0")
    m = _mirror(tmp_path, fake)
    for _ in range(3):
        _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
        assert m.ensure(t.version) is not None
        t.add([{"id": f"x{t.version}", "vector": [1.0] * DIMS, "payload_json": "{}"}])
        t.checkout_latest()
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    assert m.ensure(t.version) is not None

    kept = sorted(int(d.name) for d in (m._base / "versions").iterdir() if d.is_dir())
    assert len(kept) <= 2 and kept[-1] == t.version
    assert (tmp_path / "m" / "bkt" / "current").resolve() == m._staging_dir(t.version).resolve()


def test_over_cap_returns_none(tmp_path):
    fake = FakeS3()
    t = _make_remote_table(tmp_path / "remote", "mem0")
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    m = _mirror(tmp_path, fake, max_bytes=1)  # 1 byte cap -> always over
    assert m.ensure(t.version) is None


def test_crash_mid_sync_rebuilds(tmp_path):
    fake = FakeS3()
    t = _make_remote_table(tmp_path / "remote", "mem0")
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    m = _mirror(tmp_path, fake)
    # Simulate a crashed sync: staging dir exists without the complete marker
    staging = m._staging_dir(t.version)
    (staging / "mem0.lance").mkdir(parents=True)

    ds = m.ensure(t.version)

    assert ds is not None and (staging / _COMPLETE).exists()
    assert (m._base / "current").resolve() == staging.resolve()


def test_second_process_adopts_without_download(tmp_path):
    fake = FakeS3()
    t = _make_remote_table(tmp_path / "remote", "mem0")
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    m1 = _mirror(tmp_path, fake)
    assert m1.ensure(t.version) is not None
    fake.get_calls.clear()

    m2 = _mirror(tmp_path, fake)  # second process: adopt the completed staging dir
    ds = m2.ensure(t.version)

    assert ds is not None and m2._version == t.version
    assert fake.get_calls == []  # adopt path downloads nothing


def test_metrics_callback_records_downloads(tmp_path):
    fake = FakeS3()
    t = _make_remote_table(tmp_path / "remote", "mem0")
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    events = []
    m = _mirror(tmp_path, fake, metrics=lambda op, n: events.append((op, n)))

    assert m.ensure(t.version) is not None
    assert events and all(op == "get" and n > 0 for op, n in events)
    total = sum(n for _, n in events)
    m.ensure(t.version)
    assert sum(n for _, n in events) == total  # cached version -> no new traffic


def test_mirror_downloads_attributed_to_vectors_scope(tmp_path):
    """#4 V6 wiring: mirror downloads hit the module-level recorder as vectors/get."""
    from agentstore.usage import record_s3, set_s3_recorder

    captured = []

    class FakeRecorder:
        def record(self, op, bytes_count=0, scope="memory"):
            captured.append((op, bytes_count, scope))

    set_s3_recorder(FakeRecorder())
    try:
        from agentstore.vector_stores.lancedb_s3 import _mirror_metrics

        _mirror_metrics("get", 1234)
        assert captured == [("get", 1234, "vectors")]
        set_s3_recorder(None)
        assert record_s3("get", 1) is None  # unwired -> silent no-op, never raises
    finally:
        set_s3_recorder(None)


def test_wipe_after_collection_delete(tmp_path):
    fake = FakeS3()
    t = _make_remote_table(tmp_path / "remote", "mem0")
    _load_remote(fake, tmp_path / "remote", "vectors", "mem0")
    m = _mirror(tmp_path, fake)
    assert m.ensure(t.version) is not None

    m.wipe()

    assert m.current_dataset() is None and m._version is None
    assert not (tmp_path / "m" / "bkt").exists()


def test_read_table_fallbacks():
    """LanceDBS3._read_table: mirror disabled or mirror failure -> remote handle."""
    from agentstore.vector_stores.lancedb_s3 import LanceDBS3

    vs = LanceDBS3.__new__(LanceDBS3)
    remote = object()
    vs._table = remote
    vs._local_mirror_enabled = False
    assert vs._read_table() is remote  # disabled -> remote

    vs._local_mirror_enabled = True
    vs._local_mirror_path = "/nonexistent-mirror-root"
    vs._local_mirror_max_bytes = 1
    vs.collection_name = "mem0"
    vs.s3_uri = "s3://bkt/vectors/"
    vs._endpoint_url = vs._region_name = vs._access_key = vs._secret_key = None
    vs._mirror = None
    vs._mirror_db = vs._mirror_table = None
    vs._mirror_table_version = None

    class FakeTable:
        version = 7

    vs._table = FakeTable()
    # Mirror build fails (no real S3) -> fallback to remote handle, never raises
    assert vs._read_table() is vs._table
