"""T3 unit tests: agent integration descriptor engine.

Expected dicts are hand-computed from the legacy inline implementations
(setup._merge_opencode/_merge_zl, uninstall._reverse_merge/_reverse_merge_zl) and serve as
the parity anchor once T4 rewires those functions to delegate to this engine.
"""

import pytest

from agentstore_cli import agent_integration as ai

MCP_URL = "http://127.0.0.1:8080/mcp/"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


class TestLoadSpec:
    def test_opencode_and_zl_load(self):
        oc = ai.load_spec("opencode")
        zl = ai.load_spec("zl")
        assert oc["marker"] == "opencode"
        assert zl["marker"] == "zl"
        assert zl["governance"]["on_setup"] == "kmem.disable"
        assert oc["governance"] == {}

    def test_unknown_agent_raises(self):
        with pytest.raises(KeyError):
            ai.load_spec("claude-code")

    def test_list_agents(self):
        assert ai.list_agents() == ["opencode", "zl"]


class TestFindConfig:
    def test_opencode_candidates(self, home):
        spec = ai.load_spec("opencode")
        assert ai.find_config(spec, None, cwd=home / "proj") is None
        local = home / "proj" / "opencode.json"
        local.parent.mkdir(parents=True)
        local.write_text("{}")
        assert ai.find_config(spec, None, cwd=home / "proj") == local
        glob = home / ".config" / "opencode" / "opencode.json"
        glob.parent.mkdir(parents=True)
        glob.write_text("{}")
        assert ai.find_config(spec, None, cwd=home / "other") == glob  # local wins only in its cwd
        assert ai.find_config(spec, "/x/y.json") == __import__("pathlib").Path("/x/y.json")

    def test_zl_global_only_and_create_if_binary(self, home):
        spec = ai.load_spec("zl")
        assert ai.find_config(spec, None) is None  # no config, no binary
        binary = home / ".zhanlu" / "bin" / "zl"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\n")
        glob = home / ".config" / "zhanlu" / "zhanlu.json"
        assert ai.find_config(spec, None) == glob  # binary present => create target returned
        glob.parent.mkdir(parents=True)
        glob.write_text("{}")
        assert ai.find_config(spec, None) == glob


class TestMergeOpenCode:
    def test_empty_config(self, home):
        spec = ai.load_spec("opencode")
        merged = ai.merge_config(spec, {}, cwd=home)
        assert merged == {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {"agentstore": {"type": "remote", "url": MCP_URL, "enabled": True}},
            "share": "disabled",
            "permission": {"external_directory": "allow"},
            "plugin": [f"file://{home}/.agentstore/plugins/opencode"],
        }

    def test_preserves_user_config_and_idempotent(self, home):
        spec = ai.load_spec("opencode")
        existing = {
            "$schema": "https://custom/schema.json",
            "mcp": {"other": {"type": "local", "command": ["x"]}},
            "permission": {"edit": "ask"},
            "plugin": ["file:///other/plugin"],
            "model": "anthropic/claude",
        }
        merged = ai.merge_config(spec, existing, cwd=home)
        assert merged["$schema"] == "https://custom/schema.json"  # set_default keeps user's
        assert merged["mcp"]["other"] == {"type": "local", "command": ["x"]}
        assert merged["permission"]["edit"] == "ask"
        assert merged["permission"]["external_directory"] == "allow"
        assert merged["plugin"] == ["file:///other/plugin", f"file://{home}/.agentstore/plugins/opencode"]
        assert merged["model"] == "anthropic/claude"
        assert ai.merge_config(spec, merged, cwd=home) == merged  # idempotent

    def test_input_not_mutated(self, home):
        spec = ai.load_spec("opencode")
        existing = {"mcp": {"other": {"x": 1}}, "plugin": ["a"]}
        ai.merge_config(spec, existing, cwd=home)
        assert existing == {"mcp": {"other": {"x": 1}}, "plugin": ["a"]}


class TestMergeZl:
    def test_no_schema_no_permission(self, home):
        spec = ai.load_spec("zl")
        existing = {"permission": {"external_directory": {"~/src/*": "allow"}}}
        merged = ai.merge_config(spec, existing, cwd=home)
        assert "$schema" not in merged
        assert merged["permission"] == {"external_directory": {"~/src/*": "allow"}}  # untouched
        assert merged["share"] == "disabled"
        assert merged["plugin"] == [f"file://{home}/.agentstore/plugins/zhanlu"]
        assert merged["mcp"]["agentstore"]["url"] == MCP_URL


class TestReverseMergeOpenCode:
    def test_full_block_removed(self, home):
        spec = ai.load_spec("opencode")
        merged = ai.merge_config(spec, {"model": "m"}, cwd=home)
        restored = ai.reverse_merge_config(spec, merged, cwd=home)
        # $schema is NOT reverse-merged (legacy behavior: only mcp/plugin/share/permission)
        assert restored == {"$schema": "https://opencode.ai/config.json", "model": "m"}

    def test_value_guard_and_user_keys(self, home):
        spec = ai.load_spec("opencode")
        existing = {
            "mcp": {"agentstore": {"type": "remote", "url": MCP_URL, "enabled": True}, "mine": {}},
            "plugin": [f"file://{home}/.agentstore/plugins/opencode", "file:///mine"],
            "share": "manual",  # user changed it => kept (remove_if_value guard)
            "permission": {"external_directory": "deny", "edit": "ask"},  # changed => kept
        }
        restored = ai.reverse_merge_config(spec, existing, cwd=home)
        assert restored == {
            "mcp": {"mine": {}},
            "plugin": ["file:///mine"],
            "share": "manual",
            "permission": {"external_directory": "deny", "edit": "ask"},
        }

    def test_empty_containers_pruned_and_idempotent(self, home):
        spec = ai.load_spec("opencode")
        merged = ai.merge_config(spec, {}, cwd=home)
        once = ai.reverse_merge_config(spec, merged, cwd=home)
        assert "mcp" not in once and "plugin" not in once and "permission" not in once
        assert "share" not in once
        assert ai.reverse_merge_config(spec, once, cwd=home) == once

    def test_stale_home_prefix_plugin_entry_removed(self, home):
        """pland #41: remove_item_contains catches entries whose home prefix drifted across
        installs/platforms (live incident 2026-11-23: /home/hehe/... stale entry on macOS)."""
        spec = ai.load_spec("opencode")
        existing = {
            "plugin": [
                "file:///home/hehe/.agentstore/plugins/opencode",  # stale (drifted home)
                f"file://{home}/.agentstore/plugins/opencode",  # current install
                "file:///mine",  # user's own — preserved
            ]
        }
        restored = ai.reverse_merge_config(spec, existing, cwd=home)
        assert restored == {"plugin": ["file:///mine"]}


class TestReverseMergeZl:
    def test_permission_never_touched(self, home):
        spec = ai.load_spec("zl")
        cfg = {
            "mcp": {"agentstore": {"type": "remote", "url": MCP_URL, "enabled": True}},
            "plugin": [f"file://{home}/.agentstore/plugins/zhanlu"],
            "share": "disabled",
            "permission": {"external_directory": "allow"},  # zl spec must NOT remove this
        }
        restored = ai.reverse_merge_config(spec, cfg, cwd=home)
        assert restored == {"permission": {"external_directory": "allow"}}


class TestGovernance:
    def test_undeclared_hook_returns_none(self, home):
        assert ai.run_governance(ai.load_spec("opencode"), "on_setup") is None

    def test_zl_on_setup_calls_kmem_disable(self, home, monkeypatch):
        calls = []
        import agentstore_cli.commands.kmem as kmem

        monkeypatch.setattr(kmem, "disable_projects", lambda: calls.append("disable") or ["p1"])
        result = ai.run_governance(ai.load_spec("zl"), "on_setup")
        assert result == ["p1"]
        assert calls == ["disable"]


class TestSpecFilesValid:
    @pytest.mark.parametrize("agent", ["opencode", "zl"])
    def test_descriptor_shape(self, agent):
        spec = ai.load_spec(agent)
        for key in ("agent", "config_candidates", "plugin_dir", "marker", "merge", "reverse_merge"):
            assert key in spec, f"{agent}.json missing {key}"
        for op in spec["merge"] + spec["reverse_merge"]:
            assert op["op"] in {
                "set_default",
                "set",
                "append_unique",
                "remove",
                "remove_if_value",
                "remove_item",
                "remove_item_contains",
            }, f"unknown op {op}"
            assert "path" in op
