"""kmem (zl native memory) disable/restore tests — pland #37 Plan B"""

import json

import pytest

from agentstore_cli.commands import kmem


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def _mk_project(home, folder, enabled=True, display=None):
    d = home / ".local" / "share" / "zhanlu" / "memory" / folder
    d.mkdir(parents=True)
    (d / "state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "enabled": enabled,
                "autoInject": True,
                "autoConsolidate": True,
                "capture": {"mode": "selective"},
                "stats": {"lastInjectedTokens": 716},
            }
        )
    )
    (d / "manifest.json").write_text(json.dumps({"kind": "memory", "version": 1, "display": display or folder}))
    return d


def _state(home, folder):
    return json.loads((home / ".local" / "share" / "zhanlu" / "memory" / folder / "state.json").read_text())


def test_disable_backs_up_and_flips_managed_fields(fake_home):
    _mk_project(fake_home, "proj-a-hash1")
    _mk_project(fake_home, "proj-b-hash2", enabled=False)  # already off — untouched, not backed up

    disabled = kmem.disable_projects()
    assert disabled == ["proj-a-hash1"]

    state = _state(fake_home, "proj-a-hash1")
    assert state["enabled"] is False
    assert state["autoInject"] is False
    assert state["autoConsolidate"] is False
    assert state["stats"] == {"lastInjectedTokens": 716}  # unmanaged fields preserved

    manifest = json.loads((fake_home / ".agentstore" / "kmem-disabled.json").read_text())
    assert manifest["projects"]["proj-a-hash1"]["original"] == {
        "enabled": True,
        "autoInject": True,
        "autoConsolidate": True,
    }
    assert "proj-b-hash2" not in manifest["projects"]


def test_disable_idempotent_keeps_first_backup(fake_home):
    _mk_project(fake_home, "proj-a-hash1")
    kmem.disable_projects()
    # User manually re-enables with a different shape, then re-disable — backup must stay the FIRST one
    p = fake_home / ".local" / "share" / "zhanlu" / "memory" / "proj-a-hash1" / "state.json"
    state = json.loads(p.read_text())
    state["enabled"] = True
    state["autoInject"] = False  # user changed this meanwhile
    p.write_text(json.dumps(state))
    kmem.disable_projects()
    manifest = json.loads((fake_home / ".agentstore" / "kmem-disabled.json").read_text())
    assert manifest["projects"]["proj-a-hash1"]["original"]["autoInject"] is True


def test_restore_round_trip(fake_home):
    _mk_project(fake_home, "proj-a-hash1")
    kmem.disable_projects()
    restored = kmem.restore_projects()
    assert restored == ["proj-a-hash1"]
    state = _state(fake_home, "proj-a-hash1")
    assert state["enabled"] is True
    assert state["autoInject"] is True
    assert state["autoConsolidate"] is True
    # Manifest drained after full restore
    manifest = json.loads((fake_home / ".agentstore" / "kmem-disabled.json").read_text())
    assert manifest["projects"] == {}
    assert manifest["disabled_at"] is None


def test_restore_tolerates_missing_project_dir(fake_home):
    _mk_project(fake_home, "proj-a-hash1")
    kmem.disable_projects()
    # zl resets / user deletes the memory dir before uninstall
    import shutil

    shutil.rmtree(fake_home / ".local" / "share" / "zhanlu" / "memory" / "proj-a-hash1")
    restored = kmem.restore_projects()
    assert restored == []
    manifest = json.loads((fake_home / ".agentstore" / "kmem-disabled.json").read_text())
    assert manifest["projects"] == {}  # stale entry dropped


def test_status_no_memory_root(fake_home, capsys):
    kmem.status_cmd()
    assert "No zl kmem projects" in capsys.readouterr().out


def test_scan_and_disable_skip_non_dict_state(fake_home):
    """Review F2: state.json with valid JSON but non-dict content must not crash scan/disable"""
    _mk_project(fake_home, "proj-good-hash1")
    bad = fake_home / ".local" / "share" / "zhanlu" / "memory" / "proj-bad-hash9"
    bad.mkdir(parents=True)
    (bad / "state.json").write_text('["not", "a", "dict"]')

    projects = kmem._scan()
    assert [p["folder"] for p in projects] == ["proj-good-hash1"]
    assert kmem.disable_projects() == ["proj-good-hash1"]


def test_load_manifest_normalizes_non_dict(fake_home):
    """Review F2: manifest with valid JSON but wrong shape falls back to empty default (no KeyError)"""
    p = fake_home / ".agentstore"
    p.mkdir(parents=True)
    (p / "kmem-disabled.json").write_text('["garbage"]')
    assert kmem._load_manifest()["projects"] == {}
    (p / "kmem-disabled.json").write_text('{"version": 1, "projects": ["oops"]}')
    assert kmem._load_manifest()["projects"] == {}
    # disable still works on top of a garbage manifest
    _mk_project(fake_home, "proj-a-hash1")
    assert kmem.disable_projects() == ["proj-a-hash1"]


def test_restore_drops_entry_when_state_corrupt(fake_home):
    """Review F5: corrupt state.json on restore → entry dropped (zl re-scaffolds native defaults),
    manifest drains instead of retrying forever"""
    _mk_project(fake_home, "proj-a-hash1")
    kmem.disable_projects()
    sp = fake_home / ".local" / "share" / "zhanlu" / "memory" / "proj-a-hash1" / "state.json"
    sp.write_text("{corrupted")
    restored = kmem.restore_projects()
    assert restored == []
    manifest = json.loads((fake_home / ".agentstore" / "kmem-disabled.json").read_text())
    assert manifest["projects"] == {}
    assert manifest["disabled_at"] is None


def test_writes_are_atomic_no_tmp_residue(fake_home):
    """Review F4: state.json/manifest writes go through tmp+os.replace; no .tmp files left behind"""
    _mk_project(fake_home, "proj-a-hash1")
    kmem.disable_projects()
    kmem.restore_projects()
    dirs = [
        fake_home / ".agentstore",
        fake_home / ".local" / "share" / "zhanlu" / "memory" / "proj-a-hash1",
    ]
    for d in dirs:
        assert list(d.glob("*.tmp")) == []
