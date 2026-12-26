"""fastembed bootstrap (cache pinning + ModelScope fallback)

Covers: FASTEMBED_CACHE_PATH setdefault semantics (env wins), cache-complete
detection (HF layout, single revision), hub reachability probe (including
HF_ENDPOINT host override), and the ModelScope fallback end-to-end (staging
download -> hardlinked HF snapshot layout + refs/main -> staging cleanup ->
missing-file detection).
"""

import socket
from unittest.mock import MagicMock, patch

import pytest

from agentstore import fastembed_bootstrap as fb

REPO = "Qdrant/multilingual-e5-large-onnx"
MODEL = "intfloat/multilingual-e5-large"
REQUIRED = ["model.onnx", "model.onnx_data", "tokenizer.json"]
SNAPSHOT_FILES = REQUIRED + ["config.json", "tokenizer_config.json", "special_tokens_map.json"]


@pytest.fixture()
def registry_hit():
    """Pin _model_description to the e5 description without importing fastembed."""
    with patch.object(fb, "_model_description", return_value=(REPO, ["model.onnx", "model.onnx_data"])) as m:
        yield m


def _make_complete_cache(cache_dir):
    snap = fb._repo_dir(cache_dir, REPO) / "snapshots" / "abc123"
    snap.mkdir(parents=True)
    for name in SNAPSHOT_FILES:
        (snap / name).write_text("x")
    return snap


class TestCachePathPinning:
    def test_setdefault_when_unset(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
        monkeypatch.setattr(fb, "_model_description", lambda m: None)
        monkeypatch.setenv("HOME", str(tmp_path))
        fb.ensure_fastembed_model({"model": MODEL})
        assert fb.os.environ["FASTEMBED_CACHE_PATH"] == str(tmp_path / ".cache/agentstore-fastembed")

    def test_user_env_wins(self, monkeypatch):
        monkeypatch.setenv("FASTEMBED_CACHE_PATH", "/data/my-cache")
        monkeypatch.setattr(fb, "_model_description", lambda m: None)
        fb.ensure_fastembed_model({"model": MODEL})
        assert fb.os.environ["FASTEMBED_CACHE_PATH"] == "/data/my-cache"


class TestCacheComplete:
    def test_empty_cache_incomplete(self, tmp_path):
        assert fb._cache_complete(str(tmp_path), REPO, REQUIRED) is False

    def test_full_snapshot_complete(self, tmp_path):
        _make_complete_cache(str(tmp_path))
        assert fb._cache_complete(str(tmp_path), REPO, REQUIRED) is True

    def test_missing_file_incomplete(self, tmp_path):
        snap = _make_complete_cache(str(tmp_path))
        (snap / "model.onnx_data").unlink()
        assert fb._cache_complete(str(tmp_path), REPO, REQUIRED) is False

    def test_multiple_revisions_any_complete_wins(self, tmp_path):
        _make_complete_cache(str(tmp_path))
        (fb._repo_dir(str(tmp_path), REPO) / "snapshots" / "partial").mkdir()
        assert fb._cache_complete(str(tmp_path), REPO, REQUIRED) is True


class TestHubReachable:
    def test_default_host_ok(self, monkeypatch):
        monkeypatch.delenv("HF_ENDPOINT", raising=False)
        with patch.object(socket, "create_connection", return_value=MagicMock(close=lambda: None)) as conn:
            conn.return_value.__enter__ = lambda s: s
            conn.return_value.__exit__ = MagicMock(return_value=False)
            assert fb._hub_reachable() is True
        assert conn.call_args[0][0] == ("huggingface.co", 443)

    def test_endpoint_host_override(self, monkeypatch):
        monkeypatch.setenv("HF_ENDPOINT", "https://hf-mirror.com")
        with patch.object(socket, "create_connection") as conn:
            conn.return_value.__enter__ = lambda s: s
            conn.return_value.__exit__ = MagicMock(return_value=False)
            assert fb._hub_reachable() is True
        assert conn.call_args[0][0] == ("hf-mirror.com", 443)

    def test_unreachable(self, monkeypatch):
        monkeypatch.delenv("HF_ENDPOINT", raising=False)
        with patch.object(socket, "create_connection", side_effect=OSError("no route")):
            assert fb._hub_reachable() is False


class TestEnsureFlow:
    def test_cached_skips_network(self, tmp_path, monkeypatch, registry_hit):
        monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path))
        _make_complete_cache(str(tmp_path))
        with (
            patch.object(fb, "_hub_reachable", side_effect=AssertionError("must not probe")),
            patch.object(fb, "_modelscope_fallback", side_effect=AssertionError("must not download")),
        ):
            fb.ensure_fastembed_model({"model": MODEL})

    def test_reachable_skips_fallback(self, tmp_path, monkeypatch, registry_hit):
        monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path))
        with (
            patch.object(fb, "_hub_reachable", return_value=True),
            patch.object(fb, "_modelscope_fallback", side_effect=AssertionError("must not download")),
        ):
            fb.ensure_fastembed_model({"model": MODEL})

    def test_unknown_model_noop(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path))
        monkeypatch.setattr(fb, "_model_description", lambda m: None)
        with patch.object(fb, "_hub_reachable", side_effect=AssertionError("must not probe")):
            fb.ensure_fastembed_model({"model": "custom/model"})


class TestPrefetch:
    def test_cached_skips_network(self, tmp_path, monkeypatch, registry_hit):
        _make_complete_cache(str(tmp_path))
        with (
            patch.object(fb, "_hub_reachable", side_effect=AssertionError("must not probe")),
            patch.object(fb, "_download_hf", side_effect=AssertionError("must not download")),
            patch.object(fb, "_modelscope_fallback", side_effect=AssertionError("must not download")),
        ):
            result = fb.prefetch_model(MODEL, str(tmp_path))
        assert result["status"] == "cached"
        assert result["complete"] is True

    def test_offline_incomplete_raises(self, tmp_path, registry_hit):
        with pytest.raises(RuntimeError, match="offline"):
            fb.prefetch_model(MODEL, str(tmp_path), offline=True)

    def test_auto_hf_download(self, tmp_path, monkeypatch, registry_hit):
        def fake_hf(cache_dir, repo_id):
            snap = fb._repo_dir(cache_dir, repo_id) / "snapshots" / "hf"
            snap.mkdir(parents=True)
            for name in SNAPSHOT_FILES:
                (snap / name).write_text("x")
            return str(snap)

        with (
            patch.object(fb, "_hub_reachable", return_value=True),
            patch.object(fb, "_download_hf", side_effect=fake_hf),
            patch.object(fb, "_modelscope_fallback", side_effect=AssertionError("must not fallback")),
        ):
            result = fb.prefetch_model(MODEL, str(tmp_path), source="auto")
        assert result["status"] == "downloaded"
        assert result["source"] == "hf"
        assert result["complete"] is True

    def test_custom_embedder_is_not_required(self, tmp_path):
        from agentstore_cli.commands import embedder as emb

        cfg = tmp_path / "config.yaml"
        cfg.write_text("embedder:\n  provider: ollama\n  config:\n    model: qwen3-embedding:4b\n")
        result = emb.prefetch_for_config(cfg)
        assert result["required"] is False
        assert result["status"] == "not-required"

    def test_custom_embedder_status(self, tmp_path):
        from agentstore_cli.commands import embedder as emb

        cfg = tmp_path / "config.yaml"
        cfg.write_text("embedder:\n  provider: openai\n")
        result = emb.status_for_config(cfg)
        assert result["required"] is False and result["complete"] is True


class TestModelScopeFallback:
    def _fake_ms_download(self, staging, files):
        def _download(repo_id, cache_dir):
            tree = fb.Path(cache_dir) / repo_id
            for name in files:
                p = tree / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(f"payload:{name}")
            return str(tree)

        return _download

    def test_layout_materialized(self, tmp_path):
        staging = tmp_path / "_modelscope_staging"
        fake = self._fake_ms_download(staging, SNAPSHOT_FILES)
        with patch.dict(
            "sys.modules",
            {
                "modelscope": MagicMock(),
                "modelscope.hub": MagicMock(),
                "modelscope.hub.snapshot_download": MagicMock(snapshot_download=fake),
            },
        ):
            fb._modelscope_fallback(str(tmp_path), REPO, REQUIRED)

        snap = fb._repo_dir(str(tmp_path), REPO) / "snapshots" / "modelscope"
        for name in SNAPSHOT_FILES:
            assert (snap / name).read_text() == f"payload:{name}"
        # huggingface_hub reads refs verbatim (no strip) - a trailing newline breaks offline resolution
        assert (fb._repo_dir(str(tmp_path), REPO) / "refs" / "main").read_text() == "modelscope"
        assert not staging.exists()
        assert fb._cache_complete(str(tmp_path), REPO, REQUIRED) is True

        # End-to-end guard: the real fastembed/huggingface_hub offline cache
        # resolution must accept the materialized layout (regression: refs/main
        # with trailing newline is rejected by huggingface_hub >=1.30).
        from fastembed.common.model_management import ModelManagement

        resolved = ModelManagement.download_files_from_huggingface(
            REPO,
            cache_dir=str(tmp_path),
            extra_patterns=["model.onnx", "model.onnx_data"],
            local_files_only=True,
        )
        assert fb.Path(resolved) == fb._repo_dir(str(tmp_path), REPO) / "snapshots" / "modelscope"

    def test_missing_required_file_raises(self, tmp_path, monkeypatch):
        staging = tmp_path / "_modelscope_staging"
        fake = self._fake_ms_download(staging, ["model.onnx", "tokenizer.json"])  # no onnx_data
        with patch.dict(
            "sys.modules",
            {
                "modelscope": MagicMock(),
                "modelscope.hub": MagicMock(),
                "modelscope.hub.snapshot_download": MagicMock(snapshot_download=fake),
            },
        ):
            with pytest.raises(RuntimeError, match="model.onnx_data"):
                fb._modelscope_fallback(str(tmp_path), REPO, REQUIRED)

    def test_modelscope_not_installed(self, tmp_path):
        absent = {"modelscope": None, "modelscope.hub": None, "modelscope.hub.snapshot_download": None}
        with patch.dict("sys.modules", absent):
            with pytest.raises(RuntimeError, match="HF_ENDPOINT"):
                fb._modelscope_fallback(str(tmp_path), REPO, REQUIRED)
