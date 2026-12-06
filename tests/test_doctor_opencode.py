"""doctor opencode serve check: config-driven (sync disabled skips / default 4096 / custom port / CLI override)"""

import httpx

from agentstore_cli.commands import doctor

DEFAULT = "http://127.0.0.1:4096"


def _cfg(tmp_path, sync_body):
    p = tmp_path / "config.yaml"
    p.write_text(f"sync:\n{sync_body}\n")
    return str(p)


def _mock_http(monkeypatch, captured):
    def _get(url, **kw):
        captured.append(url)
        return type("R", (), {"status_code": 200})()

    monkeypatch.setattr(httpx, "get", _get)


def test_sync_disabled_skips_check(tmp_path, monkeypatch):
    """sync.enabled=false and no CLI arg specified -> skip check, don't probe port"""
    cfg = _cfg(tmp_path, "  enabled: false\n  directory: auto")
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not request")))
    r = doctor._opencode_check(cfg, DEFAULT)
    assert r["ok"] is True and "not enabled" in r["detail"]


def test_sync_enabled_default_port(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, "  enabled: true\n  directory: auto")
    captured = []
    _mock_http(monkeypatch, captured)
    r = doctor._opencode_check(cfg, DEFAULT)
    assert captured[0].startswith(DEFAULT)
    assert r["ok"] is True


def test_sync_enabled_custom_port_from_config(tmp_path, monkeypatch):
    """config custom port takes effect (fix: old version only recognized CLI arg/default 4096, would check wrong target)"""
    cfg = _cfg(tmp_path, "  enabled: true\n  directory: auto\n  opencode_url: http://127.0.0.1:4416")
    captured = []
    _mock_http(monkeypatch, captured)
    doctor._opencode_check(cfg, DEFAULT)
    assert captured[0].startswith("http://127.0.0.1:4416")


def test_cli_override_beats_config_and_disabled(tmp_path, monkeypatch):
    """Explicit CLI argument has highest priority, and checks even when sync is disabled"""
    cfg = _cfg(tmp_path, "  enabled: false")
    captured = []
    _mock_http(monkeypatch, captured)
    r = doctor._opencode_check(cfg, "http://127.0.0.1:4416")
    assert captured[0].startswith("http://127.0.0.1:4416")
    assert r["ok"] is True
