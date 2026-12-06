"""device_id loader tests (o3 review F1: read faults must never propagate).

The bare-add path calls load_device_id() on every first bare add per process; a
home-directory filesystem fault must degrade to an in-memory generated id, never 500.
"""

from agentstore.device_id import load_device_id


def test_read_oserror_falls_through_to_generate(tmp_path, monkeypatch):
    """Path-is-a-directory (IsADirectoryError, OSError subclass) on read -> regenerate"""
    home = tmp_path / "home"
    (home / ".agentstore" / "device_id").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    did = load_device_id()
    assert "-" in did and len(did.rsplit("-", 1)[1]) == 6


def test_non_utf8_content_regenerates(tmp_path, monkeypatch):
    """Corrupt non-UTF-8 identity file -> UnicodeDecodeError swallowed, regenerate"""
    home = tmp_path / "home"
    (home / ".agentstore").mkdir(parents=True)
    (home / ".agentstore" / "device_id").write_bytes(b"\xff\xfe\x00bad")
    monkeypatch.setenv("HOME", str(home))
    did = load_device_id()
    assert "-" in did and len(did.rsplit("-", 1)[1]) == 6


def test_persisted_identity_reused(tmp_path, monkeypatch):
    """Existing well-formed identity file is returned verbatim (stability)"""
    home = tmp_path / "home"
    (home / ".agentstore").mkdir(parents=True)
    (home / ".agentstore" / "device_id").write_text("myhost-a1b2c3", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    assert load_device_id() == "myhost-a1b2c3"
