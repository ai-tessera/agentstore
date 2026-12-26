"""Vector store cleanup command tests (LanceDB native optimize preview/execute)."""

import types
from datetime import timedelta

import pytest
from typer.testing import CliRunner

from agentstore.llm_client import AgentStoreConfig
from agentstore.vector_maintenance import VectorCleanupError, VectorCleanupService
from agentstore_cli.commands import storage as storage_cmd
from agentstore_cli.main import app as main_app

runner = CliRunner()


class FakeTable:
    def __init__(self, stats=None):
        self.optimize_calls = []
        self._stats = stats or {
            "total_bytes": 19_801_688,
            "num_rows": 3587,
            "num_indices": 1,
            "fragment_stats": {"num_fragments": 2},
        }

    def stats(self):
        return dict(self._stats)

    def optimize(self, **kwargs):
        self.optimize_calls.append(kwargs)
        return types.SimpleNamespace(fragments_removed=3, bytes_removed=123456)


def _service_with_fakes(table, listings):
    svc = VectorCleanupService.__new__(VectorCleanupService)
    svc.provider = "lancedb_s3"
    svc.collection = "mem0"
    svc.table_uri = "s3://bucket/vectors/mem0.lance/"
    svc.table_prefix = "vectors/mem0.lance/"
    svc.bucket = "bucket"
    svc._open_table = lambda: table
    it = iter(listings)
    svc._list_table_objects = lambda: next(it)
    return svc


def test_preview_estimates_without_calling_optimize():
    table = FakeTable()
    listing = {
        "prefix": "vectors/mem0.lance/",
        "objects": 1189,
        "bytes": 4_680_003_353,
        "breakdown": {"data": {"objects": 387, "bytes": 4_358_000_000}},
    }
    svc = _service_with_fakes(table, [listing])
    out = svc.preview()
    assert out["rows"] == 3587
    assert out["fragments"] == 2
    assert out["s3_objects"] == 1189
    assert out["s3_bytes"] == 4_680_003_353
    assert out["active_data_bytes"] == 19_801_688
    assert out["estimated_reclaim_bytes"] == 4_680_003_353 - 19_801_688
    assert table.optimize_calls == []


def test_cleanup_uses_lancedb_native_optimize_options():
    table = FakeTable()
    before = {"prefix": "vectors/mem0.lance/", "objects": 1189, "bytes": 4_680_003_353, "breakdown": {}}
    after = {"prefix": "vectors/mem0.lance/", "objects": 20, "bytes": 20_000_000, "breakdown": {}}
    svc = _service_with_fakes(table, [before, after])
    out = svc.cleanup()
    assert len(table.optimize_calls) == 1
    call = table.optimize_calls[0]
    assert call["cleanup_older_than"] == timedelta(0)
    assert call["delete_unverified"] is True
    assert out["reclaimed_bytes"] == 4_680_003_353 - 20_000_000
    assert out["reclaimed_objects"] == 1169
    assert out["rows_after"] == 3587
    assert out["fragments_after"] == 2


def test_list_table_objects_groups_prefix_and_never_reads_bodies():
    class FakePaginator:
        def paginate(self, **kwargs):
            assert kwargs == {"Bucket": "bucket", "Prefix": "vectors/mem0.lance/"}
            yield {
                "Contents": [
                    {"Key": "vectors/mem0.lance/data/a.lance", "Size": 100},
                    {"Key": "vectors/mem0.lance/data/b.lance", "Size": 200},
                    {"Key": "vectors/mem0.lance/_versions/1.manifest", "Size": 10},
                ]
            }

    class FakeS3:
        def get_paginator(self, name):
            assert name == "list_objects_v2"
            return FakePaginator()

    svc = VectorCleanupService.__new__(VectorCleanupService)
    svc.bucket = "bucket"
    svc.table_prefix = "vectors/mem0.lance/"
    svc._s3_client = lambda: FakeS3()
    out = svc._list_table_objects()
    assert out["objects"] == 3 and out["bytes"] == 310
    assert out["breakdown"]["data"] == {"objects": 2, "bytes": 300}
    assert out["breakdown"]["_versions"] == {"objects": 1, "bytes": 10}


def test_rejects_non_lancedb_provider(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        """
storage:
  backend: local
  path: ./data
vector_store:
  provider: qdrant
  qdrant:
    path: /tmp/q
llm:
  provider: openai
  config: {model: m, openai_base_url: http://localhost:1, api_key: x}
embedder:
  provider: fastembed
  config: {model: intfloat/multilingual-e5-large}
"""
    )
    with pytest.raises(VectorCleanupError, match="lancedb_s3 only"):
        VectorCleanupService(AgentStoreConfig(str(cfg)))


class TestCleanupCli:
    def _fake_service(self, preview_info=None, cleanup_result=None):
        calls = []

        class FakeService:
            def preview(self):
                calls.append("preview")
                return preview_info

            def cleanup(self):
                calls.append("cleanup")
                return cleanup_result

        return FakeService(), calls

    def test_default_previews_and_does_not_execute(self, monkeypatch):
        preview = {
            "table_uri": "s3://bucket/vectors/mem0.lance/",
            "collection_name": "mem0",
            "provider": "lancedb_s3",
            "rows": 3587,
            "fragments": 2,
            "indices": 1,
            "active_data_bytes": 19_801_688,
            "s3_objects": 1189,
            "s3_bytes": 4_680_003_353,
            "s3_breakdown": {"data": {"objects": 387, "bytes": 4_358_000_000}},
            "estimated_retained_bytes": 19_801_688,
            "estimated_reclaim_bytes": 4_680_003_353 - 19_801_688,
        }
        fake, calls = self._fake_service(preview_info=preview)
        monkeypatch.setattr(storage_cmd, "_load_service", lambda _cfg: fake)
        result = runner.invoke(main_app, ["storage", "cleanup"])
        assert result.exit_code == 0
        assert calls == ["preview"]
        out = result.output
        assert "preview only" in out
        assert "Estimated reclaimable" in out
        assert "Execution risk warning" in out
        assert "--force" in out

    def test_force_refuses_while_service_is_running(self, monkeypatch):
        fake, calls = self._fake_service(cleanup_result={})
        monkeypatch.setattr(storage_cmd, "_load_service", lambda _cfg: fake)
        monkeypatch.setattr(storage_cmd, "_service_running", lambda: True)
        result = runner.invoke(main_app, ["storage", "cleanup", "--force"])
        assert result.exit_code == 1
        assert calls == []
        assert "still running" in result.output

    def test_force_executes_after_stop_and_reports_reclaimed(self, monkeypatch):
        cleanup_result = {
            "reclaimed_bytes": 4_660_000_000,
            "reclaimed_objects": 1169,
            "rows_after": 3587,
            "fragments_after": 2,
            "before": {"objects": 1189, "bytes": 4_680_003_353},
            "after": {"objects": 20, "bytes": 20_000_000},
            "optimize_result": {"fragments_removed": 3},
        }
        fake, calls = self._fake_service(cleanup_result=cleanup_result)
        monkeypatch.setattr(storage_cmd, "_load_service", lambda _cfg: fake)
        monkeypatch.setattr(storage_cmd, "_service_running", lambda: False)
        result = runner.invoke(main_app, ["storage", "cleanup", "--force"])
        assert result.exit_code == 0
        assert calls == ["cleanup"]
        out = result.output
        assert "Execution risk warning" in out
        assert "Cleanup complete" in out
        assert "1169 objects" in out
        assert "Before: 1189 objects" in out

    def test_unsupported_target_is_rejected_without_loading_service(self, monkeypatch):
        calls = []

        def fail_load(_cfg):
            calls.append("load")
            raise AssertionError("service must not load for unsupported target")

        monkeypatch.setattr(storage_cmd, "_load_service", fail_load)
        result = runner.invoke(main_app, ["storage", "cleanup", "--target", "artifacts"])
        assert result.exit_code == 1
        assert calls == []
        assert "unsupported cleanup target" in result.output

    def test_top_level_command_registered(self):
        from agentstore_cli.main import app as main_app

        result = runner.invoke(main_app, ["storage", "--help"])
        assert result.exit_code == 0
        assert "cleanup" in result.output
