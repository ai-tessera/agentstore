"""codex_setup tests: TOML surgical editing, manifest preservation, AGENTS.md roundtrip"""

import pytest

from agentstore_cli.commands import codex_setup as cs

_BASE_CFG = """# user comment
model = "glm-5.3"
model_provider = "ecloud"

[model_providers.ecloud]
name = "ecloud"
base_url = "https://gw.example/v1"

[projects."/store/x"]
trust_level = "trusted"
"""

_URL = "http://127.0.0.1:9527/mcp"


class TestTomlEditing:
    def test_mcp_append_to_existing(self):
        new, original = cs._upsert_mcp_block(_BASE_CFG, _URL)
        assert "[mcp_servers.agentstore]" in new
        assert f'url = "{_URL}"' in new
        assert original is None
        assert _BASE_CFG.rstrip() in new  # existing content preserved

    def test_mcp_replace_existing(self):
        cfg = _BASE_CFG + '\n[mcp_servers.agentstore]\nurl = "http://old:1/mcp"\nextra = true\n'
        new, original = cs._upsert_mcp_block(cfg, _URL)
        assert "http://old:1/mcp" not in new
        assert "extra = true" not in new, "managed section is fully replaced"
        assert original is not None and "http://old:1/mcp" in original

    def test_memories_creates_section(self):
        new, originals = cs._upsert_memories(_BASE_CFG)
        assert "[memories]" in new
        assert "generate_memories = false" in new
        assert "use_memories = false" in new
        assert originals == {"generate_memories": None, "use_memories": None}

    def test_memories_modifies_preserving_other_keys(self):
        cfg = _BASE_CFG + "\n[memories]\ngenerate_memories = true\nmax_unused_days = 30\n"
        new, originals = cs._upsert_memories(cfg)
        assert "generate_memories = false" in new
        assert "max_unused_days = 30" in new, "unrelated keys preserved"
        assert originals["generate_memories"] is True
        assert originals["use_memories"] is None

    def test_roundtrip_byte_identical(self):
        text, mcp_orig = cs._upsert_mcp_block(_BASE_CFG, _URL)
        text, mem_origs = cs._upsert_memories(text)
        text = cs._strip_mcp_block(text, mcp_orig)
        text = cs._restore_memories(text, mem_origs)
        assert text == _BASE_CFG

    def test_roundtrip_with_preexisting_blocks(self):
        cfg = _BASE_CFG + '\n[mcp_servers.agentstore]\nurl = "http://old:1/mcp"\n\n[memories]\nuse_memories = true\n'
        text, mcp_orig = cs._upsert_mcp_block(cfg, _URL)
        text, mem_origs = cs._upsert_memories(text)
        text = cs._strip_mcp_block(text, mcp_orig)
        text = cs._restore_memories(text, mem_origs)
        assert 'url = "http://old:1/mcp"' in text, "preexisting mcp block restored"
        assert "use_memories = true" in text
        assert "generate_memories" not in text, "key that was absent stays absent"


class TestSetupUninstallRoundtrip:
    def _run_setup(self, tmp_path, monkeypatch, cfg_text=_BASE_CFG):
        cfg = tmp_path / "config.toml"
        cfg.write_text(cfg_text, encoding="utf-8")
        monkeypatch.setattr(cs, "CODEX_CONFIG", cfg)
        monkeypatch.setattr(cs, "CODEX_AGENTS_MD", tmp_path / "AGENTS.md")
        monkeypatch.setattr(cs, "MANIFEST", tmp_path / "manifest.json")
        monkeypatch.setattr(cs, "BACKUP_DIR", tmp_path / "backups")
        monkeypatch.setattr(cs, "HOOK_SCRIPT", tmp_path / "hook.sh")
        monkeypatch.setattr(cs, "_detect_codex", lambda: (True, "/fake/codex"))
        return cfg

    def test_setup_then_uninstall_byte_identical(self, tmp_path, monkeypatch):
        cfg = self._run_setup(tmp_path, monkeypatch)
        cs.setup_codex(write=True, mcp_url=_URL, config=str(cfg))
        assert (tmp_path / "AGENTS.md").exists()
        cs.uninstall_codex(write=True)
        assert cfg.read_text(encoding="utf-8") == _BASE_CFG
        assert not (tmp_path / "AGENTS.md").exists(), "file created by us must be removed"
        assert not (tmp_path / "manifest.json").exists()

    def test_setup_twice_uninstall_restores(self, tmp_path, monkeypatch):
        """Regression: re-running setup must not re-derive originals from modified config"""
        cfg = self._run_setup(tmp_path, monkeypatch)
        cs.setup_codex(write=True, mcp_url=_URL, config=str(cfg))
        cs.setup_codex(write=True, mcp_url=_URL, config=str(cfg))  # idempotent re-run
        cs.uninstall_codex(write=True)
        assert cfg.read_text(encoding="utf-8") == _BASE_CFG, (
            "first-setup originals must win — second setup must not clobber manifest"
        )

    def test_uninstall_without_setup_fails(self, tmp_path, monkeypatch):
        import typer

        monkeypatch.setattr(cs, "MANIFEST", tmp_path / "nope.json")
        with pytest.raises(typer.Exit):
            cs.uninstall_codex(write=True)

    def test_setup_writes_valid_toml(self, tmp_path, monkeypatch):
        import tomllib

        cfg = self._run_setup(tmp_path, monkeypatch)
        cs.setup_codex(write=True, mcp_url=_URL, config=str(cfg))
        parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
        assert parsed["mcp_servers"]["agentstore"]["url"] == _URL
        assert parsed["memories"]["generate_memories"] is False
        assert parsed["model"] == "glm-5.3", "user keys untouched"


class TestAgentsMd:
    def test_upsert_preserves_user_content(self, tmp_path):
        p = tmp_path / "AGENTS.md"
        p.write_text("# My notes\n\nkeep me\n", encoding="utf-8")
        cs._agents_md_upsert(p)
        text = p.read_text(encoding="utf-8")
        assert "keep me" in text
        assert cs._BEGIN in text
        action = cs._agents_md_strip(p, preexisting=True)
        assert p.read_text(encoding="utf-8").strip() == "# My notes\n\nkeep me"
        assert "managed section" in action

    def test_upsert_replaces_stale_section(self, tmp_path):
        p = tmp_path / "AGENTS.md"
        p.write_text(f"header\n\n{cs._BEGIN}\nOLD STALE CONTENT\n{cs._END}\n", encoding="utf-8")
        cs._agents_md_upsert(p)
        text = p.read_text(encoding="utf-8")
        assert "OLD STALE CONTENT" not in text
        assert "search_memory" in text
        assert "header" in text

    def test_strip_removes_file_we_created(self, tmp_path):
        p = tmp_path / "AGENTS.md"
        cs._agents_md_upsert(p)
        action = cs._agents_md_strip(p, preexisting=False)
        assert not p.exists()
        assert "removed file" in action

    def test_strip_removes_empty_file_even_if_preexisting(self, tmp_path):
        """Empty after strip has no user value regardless of provenance"""
        p = tmp_path / "AGENTS.md"
        p.write_text(f"{cs._BEGIN}\nx\n{cs._END}\n", encoding="utf-8")
        action = cs._agents_md_strip(p, preexisting=True)
        assert not p.exists()
        assert "empty after strip" in action


class TestHooks:
    def test_trust_hash_deterministic_and_matches_codex_algorithm(self):
        # Verified live against codex 0.170.0 on 2026-11-20 (hook fired without
        # --dangerously-bypass-hook-trust with exactly this hash)
        h = cs._hook_trust_hash("/home/hehe/.agentstore/codex-session-start-hook.sh")
        assert h == "sha256:6e9916bcacf09bdc08444ee5c7febbbbde9614e5fde69ea78c876dac8070f36a"

    def test_hooks_block_structure(self, tmp_path):
        import tomllib

        cfg = tmp_path / "config.toml"
        block = cs._hooks_block(cfg, "/x/hook.sh", timeout=5)
        parsed = tomllib.loads(block)
        handler = parsed["hooks"]["SessionStart"][0]["hooks"][0]
        assert handler["type"] == "command"
        assert handler["command"] == "/x/hook.sh"
        assert handler["timeout"] == 5
        state_key = f"{cfg}:session_start:0:0"
        state = parsed["hooks"]["state"][state_key]
        assert state["trusted_hash"] == cs._hook_trust_hash("/x/hook.sh", 5)
        assert state["enabled"] is True

    def test_strip_hooks_block_roundtrip(self, tmp_path):
        base = '[model_providers.x]\nname = "y"\n'
        cfg = tmp_path / "config.toml"
        text = base + "\n" + cs._hooks_block(cfg, "/x/hook.sh")
        assert cs._strip_hooks_block(text) == base

    def test_strip_hooks_block_noop_when_absent(self):
        text = 'a = "b"\n'
        assert cs._strip_hooks_block(text) == text

    def test_setup_installs_hook_and_uninstall_removes(self, tmp_path, monkeypatch):
        cfg = tmp_path / "config.toml"
        cfg.write_text(_BASE_CFG, encoding="utf-8")
        monkeypatch.setattr(cs, "CODEX_CONFIG", cfg)
        monkeypatch.setattr(cs, "CODEX_AGENTS_MD", tmp_path / "AGENTS.md")
        monkeypatch.setattr(cs, "MANIFEST", tmp_path / "manifest.json")
        monkeypatch.setattr(cs, "BACKUP_DIR", tmp_path / "backups")
        monkeypatch.setattr(cs, "HOOK_SCRIPT", tmp_path / "hook.sh")
        monkeypatch.setattr(cs, "_detect_codex", lambda: (True, "/fake/codex"))
        cs.setup_codex(write=True, mcp_url=_URL, config=str(cfg))
        hook = tmp_path / "hook.sh"
        assert hook.exists() and hook.stat().st_mode & 0o111, "script executable"
        assert "http://127.0.0.1:9527" in hook.read_text(encoding="utf-8")
        text = cfg.read_text(encoding="utf-8")
        assert cs._HOOKS_BEGIN in text and "trusted_hash" in text
        cs.uninstall_codex(write=True)
        assert not hook.exists()
        assert cfg.read_text(encoding="utf-8") == _BASE_CFG
