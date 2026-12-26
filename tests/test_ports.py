"""Port selection helpers: explicit/auto/existing binding resolution."""

import pytest

from agentstore_cli import daemon


class TestSelectPort:
    def test_explicit_free(self, monkeypatch):
        monkeypatch.setattr(daemon, "port_available", lambda port: True)
        assert daemon.select_port("9527") == 9527
        assert daemon.select_port(9601) == 9601

    def test_explicit_busy_raises(self, monkeypatch):
        monkeypatch.setattr(daemon, "port_available", lambda port: False)
        with pytest.raises(ValueError, match="already in use"):
            daemon.select_port(9527)

    def test_explicit_busy_allowed_when_existing_active(self, monkeypatch):
        monkeypatch.setattr(daemon, "port_available", lambda port: False)
        assert daemon.select_port(9527, existing=9527, existing_active=True) == 9527

    def test_auto_picks_free_port(self, monkeypatch):
        monkeypatch.setattr(daemon, "port_available", lambda port: port == 8123)
        monkeypatch.setattr(daemon, "read_port", lambda: None)
        assert daemon.select_port("auto") == 8123

    def test_auto_preserves_active_existing(self, monkeypatch):
        monkeypatch.setattr(daemon, "port_available", lambda port: False)
        assert daemon.select_port("auto", existing=9527, existing_active=True) == 9527

    def test_existing_inactive_free_is_preserved(self, monkeypatch):
        monkeypatch.setattr(daemon, "port_available", lambda port: port == 9601)
        assert daemon.select_port(None, existing=9601, existing_active=False) == 9601

    def test_existing_occupied_falls_back(self, monkeypatch):
        monkeypatch.setattr(daemon, "port_available", lambda port: port == 8081)
        monkeypatch.setattr(daemon, "read_port", lambda: 8080)
        assert daemon.select_port(None, existing=9601, existing_active=False) == 8081
