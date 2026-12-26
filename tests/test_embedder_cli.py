"""agentstore embedder CLI: custom-provider skip and cache check behavior."""

from typer.testing import CliRunner

from agentstore_cli.main import app

runner = CliRunner()


def _write_config(home, monkeypatch, body):
    state = home / ".agentstore"
    state.mkdir(parents=True)
    cfg = state / "config.yaml"
    cfg.write_text(body)
    monkeypatch.setenv("AGENTSTORE_CONFIG", str(cfg))


def test_prefetch_skips_custom_embedder(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_config(tmp_path, monkeypatch, "embedder:\n  provider: ollama\n  config:\n    model: qwen3-embedding:4b\n")
    result = runner.invoke(app, ["embedder", "prefetch"])
    assert result.exit_code == 0
    assert "not required" in result.output


def test_check_missing_fastembed_fails(tmp_path, monkeypatch):
    from agentstore import fastembed_bootstrap as fb

    monkeypatch.setenv("HOME", str(tmp_path))
    _write_config(
        tmp_path,
        monkeypatch,
        "embedder:\n  provider: fastembed\n  config:\n    model: intfloat/multilingual-e5-large\n",
    )
    monkeypatch.setattr(
        fb,
        "model_cache_status",
        lambda model, cache: {
            "model": model,
            "cache_dir": "/cache",
            "hf_repo": "Qdrant/multilingual-e5-large-onnx",
            "required": ["model.onnx", "tokenizer.json"],
            "snapshot": None,
            "complete": False,
            "known": True,
        },
    )
    result = runner.invoke(app, ["embedder", "prefetch", "--check"])
    assert result.exit_code == 1
    assert "not cached" in result.output


def test_check_non_fastembed_passes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_config(
        tmp_path,
        monkeypatch,
        "embedder:\n  provider: openai\n  config:\n    model: text-embedding-3-small\n",
    )
    result = runner.invoke(app, ["embedder", "prefetch", "--check"])
    assert result.exit_code == 0
    assert "not required" in result.output


def test_malformed_config_fails_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    _write_config(tmp_path, monkeypatch, "embedder: [\n")
    result = runner.invoke(app, ["embedder", "prefetch", "--check"])
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Fastembed prefetch failed" in result.output
