"""agentstore import docs command tests (preview/--write/--glob/--tags/--infer)"""

import pytest
from typer.testing import CliRunner

from agentstore_cli.main import app

runner = CliRunner()


@pytest.fixture
def docs_dir(tmp_path):
    (tmp_path / "guide.md").write_text("# 指南\n\n内容甲。", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("笔记内容。", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "spec.pdf").write_bytes(b"%PDF-1.4 fake")
    (tmp_path / "code.py").write_text("print(1)", encoding="utf-8")  # non-doc file, should be excluded
    return tmp_path


@pytest.fixture
def mock_client(monkeypatch):
    posted = []

    class FakeClient:
        def __init__(self, url=None, timeout=30.0):
            pass

        def post(self, path, json=None):
            assert path == "/knowledge/docs"
            posted.append(json)

            class R:
                status_code = 200

                def json(self):
                    if json.get("dry_run"):
                        return {
                            "source": json["source"],
                            "chunks_total": 3,
                            "chunks_new": 3,
                            "chunks_skipped": 0,
                            "dry_run": True,
                        }
                    return {
                        "source": json["source"],
                        "chunks_total": 3,
                        "chunks_new": 3,
                        "chunks_skipped": 0,
                        "memories_created": 3,
                        "dry_run": False,
                    }

            return R()

        def close(self):
            pass

    monkeypatch.setattr("agentstore_cli.commands.docs_importer.Client", FakeClient)
    return posted


class TestPreview:
    def test_preview_default_no_write(self, docs_dir, mock_client):
        result = runner.invoke(app, ["import", "docs", str(docs_dir)])
        assert result.exit_code == 0
        assert "Knowledge import plan" in result.output
        # default extension set: md/txt/pdf three, exclude code.py
        assert len(mock_client) == 3
        assert all(p["dry_run"] is True for p in mock_client)
        # relative path as source (preserves subdirectory structure)
        sources = {p["source"] for p in mock_client}
        assert sources == {"guide.md", "notes.txt", "sub/spec.pdf"}

    def test_preview_glob_narrows_files(self, docs_dir, mock_client):
        result = runner.invoke(app, ["import", "docs", str(docs_dir), "--glob", "**/*.md"])
        assert result.exit_code == 0
        assert len(mock_client) == 1
        assert mock_client[0]["source"] == "guide.md"

    def test_preview_tags_and_infer_flags(self, docs_dir, mock_client):
        result = runner.invoke(
            app,
            [
                "import",
                "docs",
                str(docs_dir),
                "--tags",
                "网关, 运维手册",
                "--infer",
            ],
        )
        assert result.exit_code == 0
        assert "mode: infer" in result.output
        assert all(p["tags"] == ["网关", "运维手册"] for p in mock_client)
        assert all(p["infer"] is True for p in mock_client)

    def test_single_file_import(self, docs_dir, mock_client):
        result = runner.invoke(app, ["import", "docs", str(docs_dir / "guide.md")])
        assert result.exit_code == 0
        assert len(mock_client) == 1
        assert mock_client[0]["source"] == "guide.md"

    def test_no_docs_found(self, tmp_path, mock_client):
        result = runner.invoke(app, ["import", "docs", str(tmp_path)])
        assert result.exit_code == 0
        assert "No importable documents found" in result.output
        assert len(mock_client) == 0


class TestWrite:
    def test_write_imports_each_file(self, docs_dir, mock_client):
        result = runner.invoke(app, ["import", "docs", str(docs_dir), "--write"])
        assert result.exit_code == 0
        assert "Import complete" in result.output
        dry = [p for p in mock_client if p["dry_run"]]
        real = [p for p in mock_client if not p["dry_run"]]
        assert len(dry) == 3 and len(real) == 3
        # pdf via base64 binary, md/txt via text
        by_source = {p["source"]: p for p in real}
        assert "content_base64" in by_source["sub/spec.pdf"]
        assert "content" in by_source["guide.md"]
        assert "content" in by_source["notes.txt"]

    def test_write_partial_failure_exit_1(self, docs_dir, monkeypatch):
        class FlakyClient:
            def __init__(self, url=None, timeout=30.0):
                pass

            def post(self, path, json=None):
                fail = json["source"] == "notes.txt" and not json["dry_run"]
                base = {"source": json["source"], "chunks_total": 1, "chunks_new": 1, "chunks_skipped": 0}
                body = base if json["dry_run"] else {**base, "memories_created": 1}

                class R:
                    status_code = 500 if fail else 200
                    text = "server error"

                    def json(self):
                        return body

                return R()

            def close(self):
                pass

        monkeypatch.setattr("agentstore_cli.commands.docs_importer.Client", FlakyClient)
        result = runner.invoke(app, ["import", "docs", str(docs_dir), "--write"])
        assert result.exit_code == 1
        assert "failed 1" in result.output


class TestKnowledgeCommand:
    """agentstore knowledge list/get (import docs read side)"""

    @pytest.fixture
    def mock_knowledge_client(self, monkeypatch, tmp_path):
        class FakeClient:
            def __init__(self, url=None, timeout=30.0):
                pass

            def get(self, path, **params):
                class R:
                    status_code = 200 if params.get("source") != "missing.md" else 404

                    def json(self):
                        if path == "/knowledge/docs":
                            return {
                                "total": 2,
                                "docs": [
                                    {
                                        "source": "guide.md",
                                        "chunks": 3,
                                        "tags": ["运维"],
                                        "s3_path": "s3://b/knowledge/default/guide.md",
                                        "updated_at": 1792738437.0,
                                    },
                                    {
                                        "source": "spec.pdf",
                                        "chunks": 1,
                                        "tags": [],
                                        "s3_path": "s3://b/knowledge/default/spec.pdf",
                                        "updated_at": 1792738437.0,
                                    },
                                ],
                            }
                        return {
                            "source": params["source"],
                            "encoding": "text",
                            "s3_path": "s3://b/x",
                            "tags": [],
                            "truncated": False,
                            "content": "# 指南原文\n\n超时 47 秒。",
                        }

                return R()

            def close(self):
                pass

        monkeypatch.setattr("agentstore_cli.commands.knowledge.Client", FakeClient)
        return tmp_path

    def test_list_renders_table(self, mock_knowledge_client):
        result = runner.invoke(app, ["knowledge", "list"])
        assert result.exit_code == 0
        assert "Knowledge documents (2)" in result.output
        assert "guide.md" in result.output and "spec.pdf" in result.output

    def test_get_print_and_output_and_404(self, mock_knowledge_client, tmp_path):
        # print mode
        result = runner.invoke(app, ["knowledge", "get", "guide.md"])
        assert result.exit_code == 0
        assert "超时 47 秒" in result.output
        # -o write file
        out = tmp_path / "out.md"
        result = runner.invoke(app, ["knowledge", "get", "guide.md", "-o", str(out)])
        assert result.exit_code == 0
        assert out.read_text(encoding="utf-8") == "# 指南原文\n\n超时 47 秒。"
        # 404 user-friendly error
        result = runner.invoke(app, ["knowledge", "get", "missing.md"])
        assert result.exit_code == 1
        assert "not found" in result.output


class TestIdempotentDisplay:
    def test_already_imported_shows_note(self, docs_dir, monkeypatch):
        class DoneClient:
            def __init__(self, url=None, timeout=30.0):
                pass

            def post(self, path, json=None):
                class R:
                    status_code = 200

                    def json(self):
                        return {
                            "source": json["source"],
                            "chunks_total": 3,
                            "chunks_new": 0,
                            "chunks_skipped": 3,
                            "dry_run": True,
                        }

                return R()

            def close(self):
                pass

        monkeypatch.setattr("agentstore_cli.commands.docs_importer.Client", DoneClient)
        result = runner.invoke(app, ["import", "docs", str(docs_dir)])
        assert result.exit_code == 0
        assert "All documents already imported" in result.output
