"""Tests for mem0 env bootstrap (MEM0_DIR / MEM0_TELEMETRY before import)."""

import os
import subprocess
import sys
from pathlib import Path

from agentstore.mem0_env import configure_mem0_environment, default_mem0_dir, resolve_config_path


def test_defaults_put_mem0_state_under_agentstore_and_disable_telemetry(tmp_path):
    env = {"HOME": str(tmp_path)}
    configure_mem0_environment(environ=env)
    assert env["MEM0_DIR"] == str(tmp_path / ".agentstore" / ".mem0")
    assert env["MEM0_TELEMETRY"] == "false"
    assert default_mem0_dir(env) == env["MEM0_DIR"]


def test_config_env_is_injected_before_defaults(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "env:\n  HF_ENDPOINT: https://hf-mirror.com\n  MEM0_TELEMETRY: 'true'\n  MEM0_DIR: /tmp/from-config\n",
        encoding="utf-8",
    )
    env = {"HOME": str(tmp_path)}
    configure_mem0_environment(cfg, environ=env)
    assert env["HF_ENDPOINT"] == "https://hf-mirror.com"
    assert env["MEM0_TELEMETRY"] == "true"
    assert env["MEM0_DIR"] == "/tmp/from-config"


def test_shell_env_wins_over_config_and_defaults(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("env:\n  HF_ENDPOINT: config\n  MEM0_TELEMETRY: 'true'\n", encoding="utf-8")
    env = {
        "HOME": str(tmp_path),
        "HF_ENDPOINT": "shell",
        "MEM0_TELEMETRY": "false",
        "MEM0_DIR": "/shell/mem0",
    }
    configure_mem0_environment(cfg, environ=env)
    assert env["HF_ENDPOINT"] == "shell"
    assert env["MEM0_TELEMETRY"] == "false"
    assert env["MEM0_DIR"] == "/shell/mem0"


def test_empty_and_invalid_values_fall_back_to_defaults(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("env: [unterminated", encoding="utf-8")
    env = {"HOME": str(tmp_path), "MEM0_DIR": "", "MEM0_TELEMETRY": "  "}
    configure_mem0_environment(cfg, environ=env)
    assert env["MEM0_DIR"] == str(tmp_path / ".agentstore" / ".mem0")
    assert env["MEM0_TELEMETRY"] == "false"


def test_resolve_config_path_order(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(tmp_path)
    explicit = tmp_path / "explicit.yaml"
    explicit.write_text("env: {}\n", encoding="utf-8")
    assert resolve_config_path({"HOME": str(home), "AGENTSTORE_CONFIG": str(explicit)}) == explicit

    user_cfg = home / ".agentstore" / "config.yaml"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text("env: {}\n", encoding="utf-8")
    assert resolve_config_path({"HOME": str(home), "AGENTSTORE_CONFIG": str(tmp_path / "missing.yaml")}) == user_cfg

    user_cfg.unlink()
    cwd_cfg = tmp_path / "config.yaml"
    cwd_cfg.write_text("env: {}\n", encoding="utf-8")
    assert resolve_config_path({"HOME": str(home)}) == cwd_cfg


def test_imported_mem0_uses_bootstrapped_dir_and_telemetry_off(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEM0_") and k != "AGENTSTORE_CONFIG"}
    env["HOME"] = str(home)
    code = (
        "from agentstore.mem0_env import configure_mem0_environment\n"
        "configure_mem0_environment()\n"
        "import mem0.memory.setup as setup\n"
        "from mem0.configs.base import MemoryConfig\n"
        "import mem0.memory.telemetry as telemetry\n"
        "print(setup.mem0_dir)\n"
        "print(MemoryConfig().history_db_path)\n"
        "print(telemetry.MEM0_TELEMETRY)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.strip().splitlines()
    expected_dir = str(home / ".agentstore" / ".mem0")
    assert lines == [expected_dir, str(Path(expected_dir) / "history.db"), "False"]


def test_memory_service_import_bootstraps_from_agentstore_config(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    mem0_dir = tmp_path / "mem0-from-config"
    cfg = tmp_path / "custom.yaml"
    cfg.write_text(
        f"env:\n  MEM0_DIR: {mem0_dir}\n  MEM0_TELEMETRY: 'false'\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEM0_")}
    env["HOME"] = str(home)
    env["AGENTSTORE_CONFIG"] = str(cfg)
    code = (
        "import os\n"
        "import agentstore.memory_service\n"
        "import mem0.memory.setup as setup\n"
        "print(setup.mem0_dir)\n"
        "print(os.environ['MEM0_TELEMETRY'])\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines() == [str(mem0_dir), "false"]
