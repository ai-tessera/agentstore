"""agentstore CLI tests (typer CliRunner + mock Client)"""

import json
from datetime import UTC

import pytest
from typer.testing import CliRunner

from agentstore_cli.main import app

runner = CliRunner()


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data or {}
        self.text = json.dumps(self._data)

    def json(self):
        return self._data


class FakeClient:
    """Fake client returning preset responses keyed by path"""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls = []

    def __call__(self, url=None, timeout=30.0):
        return self

    def _match(self, method, path):
        self.calls.append((method, path))
        return self.routes.get((method, path), FakeResponse(404, {"detail": "not found"}))

    def get(self, path, **params):
        return self._match("GET", path)

    def post(self, path, json=None):
        self.calls.append(("POST", path, json))
        return self._match("POST", path)

    def delete(self, path, **params):
        return self._match("DELETE", path)

    def put(self, path, json=None):
        self.calls.append(("PUT", path, json))
        return self._match("PUT", path)

    def patch(self, path, json=None):
        self.calls.append(("PATCH", path, json))
        return self._match("PATCH", path)

    def upload(self, path, file_path=None, fields=None):
        self.calls.append(("UPLOAD", path, file_path, fields))
        return self._match("POST", path)

    def close(self):
        pass


@pytest.fixture
def mock_client(monkeypatch):
    """Replace Client in all command modules with FakeClient factory"""
    state = {"routes": {}}

    def factory(routes):
        state["routes"] = routes

        class C(FakeClient):
            def __init__(self, url=None, timeout=30.0):
                super().__init__(state["routes"])
                state["instances"].append(self)

        C.state = state  # Let tests retrieve instance-level call records
        return C

    state["instances"] = []
    return factory


class TestMemCommands:
    def test_mem_add(self, monkeypatch, mock_client):
        routes = {
            ("POST", "/v3/memories/add/"): FakeResponse(
                200, {"results": [], "memories_created": 1, "session_id": "s1", "session_path": "s3://x"}
            )
        }
        for mod in ("agentstore_cli.commands.mem",):
            monkeypatch.setattr("agentstore_cli.commands.mem.Client", mock_client(routes))
        result = runner.invoke(app, ["mem", "add", "我喜欢 pnpm"])
        assert result.exit_code == 0
        assert "Stored 1 memories" in result.output

    def test_mem_add_session_flag(self, monkeypatch, mock_client):
        """--session explicitly assigns to specified session"""
        routes = {
            ("POST", "/v3/memories/add/"): FakeResponse(
                200, {"results": [], "memories_created": 1, "session_id": "proj-x", "session_path": "s3://x"}
            )
        }
        client_cls = mock_client(routes)
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", client_cls)
        result = runner.invoke(app, ["mem", "add", "记住这个", "--session", "proj-x"])
        assert result.exit_code == 0
        posts = [c for c in client_cls.state["instances"][0].calls if len(c) == 3]
        body = posts[-1][2]
        assert body["session_id"] == "proj-x"

    def test_mem_add_default_no_session_id(self, monkeypatch, mock_client):
        """Without --session, body has no session_id (server assigns to daily aggregate session)"""
        routes = {
            ("POST", "/v3/memories/add/"): FakeResponse(
                200, {"results": [], "memories_created": 1, "session_id": "manual-adds-20261104"}
            )
        }
        client_cls = mock_client(routes)
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", client_cls)
        result = runner.invoke(app, ["mem", "add", "随手记"])
        assert result.exit_code == 0
        posts = [c for c in client_cls.state["instances"][0].calls if len(c) == 3]
        body = posts[-1][2]
        assert "session_id" not in body

    def test_mem_search(self, monkeypatch, mock_client):
        routes = {
            ("POST", "/v3/memories/search/"): FakeResponse(
                200, {"results": [{"memory": "用户用 pnpm", "score": 0.65}], "total": 1}
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", mock_client(routes))
        result = runner.invoke(app, ["mem", "search", "包管理器"])
        assert result.exit_code == 0
        assert "用户用 pnpm" in result.output
        assert "0.650" in result.output

    def test_mem_search_empty(self, monkeypatch, mock_client):
        routes = {("POST", "/v3/memories/search/"): FakeResponse(200, {"results": [], "total": 0})}
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", mock_client(routes))
        result = runner.invoke(app, ["mem", "search", "不存在的东西"])
        assert result.exit_code == 0
        assert "No matching memories found" in result.output

    def test_mem_list(self, monkeypatch, mock_client):
        routes = {
            ("POST", "/v3/memories/"): FakeResponse(
                200,
                {
                    "count": 1,
                    "results": [
                        {"id": "abc123def456", "memory": "dark theme", "created_at": "2026-11-02T12:30:55+00:00"}
                    ],
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", mock_client(routes))
        result = runner.invoke(app, ["mem", "list"])
        assert result.exit_code == 0
        assert "dark theme" in result.output
        # Created time column: UTC ISO8601 → local MM-DD HH:mm short format
        from datetime import datetime

        expected = datetime.fromisoformat("2026-11-02T12:30:55+00:00").astimezone().strftime("%m-%d %H:%M")
        assert expected in result.output

    def test_mem_list_type_and_tags_columns(self, monkeypatch, mock_client):
        """mem list tag layering: type column separate + tags column (no inline text prefix)"""
        routes = {
            ("POST", "/v3/memories/"): FakeResponse(
                200,
                {
                    "count": 3,
                    "results": [
                        {
                            "id": "k1",
                            "memory": "文档切片内容",
                            "metadata": {"type": "knowledge", "tags": ["运维", "巡检"]},
                        },
                        {"id": "e1", "memory": "【情节】修 401", "metadata": {"type": "episode"}},
                        {"id": "f1", "memory": "用户用 pnpm", "metadata": {}},
                    ],
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", mock_client(routes))
        result = runner.invoke(app, ["mem", "list"])
        assert result.exit_code == 0
        assert "knowledge" in result.output  # Type column
        assert "运维" in result.output  # Tags column
        assert "episode" in result.output
        assert "用户用 pnpm" in result.output
        assert "[知识]" not in result.output  # Old inline prefix removed

    def test_mem_list_pagination_footer(self, monkeypatch, mock_client):
        """mem list --size enables server-side pagination with footer"""
        routes = {
            ("POST", "/v3/memories/"): FakeResponse(
                200,
                {
                    "count": 57,
                    "page": 2,
                    "page_size": 50,
                    "results": [{"id": "p2", "memory": "第二页记忆", "created_at": "2026-11-03T01:00:00+00:00"}],
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", mock_client(routes))
        result = runner.invoke(app, ["mem", "list", "--size", "50", "--page", "2"])
        assert result.exit_code == 0
        assert "Page 2" in result.output
        assert "total 57" in result.output

    def test_mem_tag_add_and_remove(self, monkeypatch, mock_client):
        """mem tag: read current tags → add/remove merge → PUT write-back"""
        routes = {
            ("GET", "/v1/memories/m1/"): FakeResponse(
                200, {"id": "m1", "memory": "x", "metadata": {"tags": ["旧标签"]}}
            ),
            ("PUT", "/v1/memories/m1/"): FakeResponse(200, {"message": "ok"}),
        }
        client_cls = mock_client(routes)
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", client_cls)
        result = runner.invoke(app, ["mem", "tag", "m1", "--add", "新标签", "--remove", "旧标签"])
        assert result.exit_code == 0
        assert "新标签" in result.output
        # PUT writes back merged result
        put_call = [c for inst in client_cls.state["instances"] for c in inst.calls if c[0] == "PUT"]
        assert put_call and put_call[0][2]["metadata"]["tags"] == ["新标签"]

    def test_mem_clear_requires_confirm(self, monkeypatch, mock_client):
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", mock_client({}))
        result = runner.invoke(app, ["mem", "clear"], input="n\n")
        assert result.exit_code != 0  # Confirmation rejected

    def test_mem_clear_yes(self, monkeypatch, mock_client):
        routes = {("DELETE", "/v1/memories/"): FakeResponse(200, {"message": "ok", "deleted": 3})}
        monkeypatch.setattr("agentstore_cli.commands.mem.Client", mock_client(routes))
        result = runner.invoke(app, ["mem", "clear", "--yes"])
        assert result.exit_code == 0
        assert "deleted 3" in result.output


class TestArtCommands:
    def test_art_save(self, monkeypatch, mock_client, tmp_path):
        f = tmp_path / "report.md"
        f.write_text("# 周报")
        routes = {
            ("POST", "/artifacts/upload"): FakeResponse(
                200, {"artifact_id": "art-12345678", "s3_path": "s3://b/artifacts/default/cli/art-12345678.md"}
            )
        }
        client_cls = mock_client(routes)
        monkeypatch.setattr("agentstore_cli.commands.art.Client", client_cls)
        result = runner.invoke(app, ["art", "save", str(f), "--tags", "report, q3"])
        assert result.exit_code == 0
        assert "art-12345678" in result.output
        fields = client_cls.state["instances"][0].calls[0][3]
        assert fields["filename"] == "report.md"
        assert fields["tags"] == "report,q3"
        assert "description" not in fields

    def test_art_get_not_found(self, monkeypatch, mock_client):
        monkeypatch.setattr("agentstore_cli.commands.art.Client", mock_client({}))
        result = runner.invoke(app, ["art", "get", "art-nonexist"])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_art_list(self, monkeypatch, mock_client):
        routes = {
            ("GET", "/artifacts"): FakeResponse(
                200,
                {
                    "artifacts": [
                        {
                            "artifact_id": "art-1",
                            "filename": "report.md",
                            "type": "md",
                            "session_id": "s1",
                            "description": "Q3 report",
                            "tags": ["q3"],
                            "created_at": 1792300000.0,
                            "updated_at": 1792303600.0,
                        }
                    ],
                    "total": 1,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.art.Client", mock_client(routes))
        result = runner.invoke(app, ["art", "list"])
        assert result.exit_code == 0
        assert "art-1" in result.output
        assert "report.md" in result.output
        assert "Q3 report" in result.output
        assert "q3" in result.output

    def test_art_list_pagination_footer(self, monkeypatch, mock_client):
        routes = {
            ("GET", "/artifacts"): FakeResponse(
                200,
                {
                    "artifacts": [{"artifact_id": "art-2", "type": "md", "session_id": "s1"}],
                    "total": 57,
                    "page": 2,
                    "page_size": 50,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.art.Client", mock_client(routes))
        result = runner.invoke(app, ["art", "list", "--size", "50", "--page", "2"])
        assert result.exit_code == 0
        assert "Page 2" in result.output
        assert "page size 50" in result.output
        assert "total 57" in result.output

    def test_art_update(self, monkeypatch, mock_client):
        routes = {("PATCH", "/artifacts/art-1"): FakeResponse(200, {"artifact_id": "art-1", "filename": "new.pdf"})}
        client_cls = mock_client(routes)
        monkeypatch.setattr("agentstore_cli.commands.art.Client", client_cls)
        result = runner.invoke(app, ["art", "update", "art-1", "--name", "new.pdf", "--desc", "Q4", "--tags", "a, b"])
        assert result.exit_code == 0
        assert "art-1" in result.output
        patch_call = [c for c in client_cls.state["instances"][0].calls if c[0] == "PATCH"][0]
        assert patch_call[2] == {"filename": "new.pdf", "description": "Q4", "tags": ["a", "b"]}

    def test_art_update_requires_field(self, monkeypatch, mock_client):
        monkeypatch.setattr("agentstore_cli.commands.art.Client", mock_client({}))
        result = runner.invoke(app, ["art", "update", "art-1"])
        assert result.exit_code == 1
        assert "Specify at least one" in result.output


class TestBackupCommands:
    def test_backup(self, monkeypatch, mock_client):
        routes = {("POST", "/backups"): FakeResponse(200, {"synced": 2, "skipped": 1, "errors": []})}
        monkeypatch.setattr("agentstore_cli.client.Client", mock_client(routes))
        result = runner.invoke(app, ["backup"])
        assert result.exit_code == 0
        assert "new 2" in result.output

    def test_backup_sessions(self, monkeypatch, mock_client):
        routes = {
            ("GET", "/backups"): FakeResponse(
                200, {"sessions": [{"session_id": "ses_x", "messages": 3, "synced_at": 1792300000.0}], "total": 1}
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.backup.Client", mock_client(routes))
        result = runner.invoke(app, ["__backup_internal", "sessions"])
        assert result.exit_code == 0
        assert "ses_x" in result.output

    def test_backup_export(self, monkeypatch, mock_client, tmp_path):
        routes = {
            ("GET", "/backups/ses_x"): FakeResponse(
                200, {"info": {"id": "ses_x"}, "messages": [{"info": {"role": "user"}}]}
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.backup.Client", mock_client(routes))
        out = tmp_path / "out.json"
        result = runner.invoke(app, ["__backup_internal", "export", "ses_x", "-o", str(out)])
        assert result.exit_code == 0
        assert out.exists()
        data = json.loads(out.read_text())
        assert data["info"]["id"] == "ses_x"


class TestSessionCommands:
    def test_session_list(self, monkeypatch, mock_client):
        routes = {
            ("GET", "/sessions"): FakeResponse(
                200,
                {
                    "sessions": [
                        {"session_id": "ses_e5927a55cffeVhENVfsb3khjef"},
                        {"session_id": "ses_f18bd637fffeQAMUahI0mjSi92"},
                    ],
                    "total": 2,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "list"])
        assert result.exit_code == 0
        assert "ses_e5927a55cffeVhENVfsb3khjef" in result.output
        assert "ses_f18bd637fffeQAMUahI0mjSi92" in result.output

    def test_session_list_hides_auto_sessions(self, monkeypatch, mock_client):
        """Default hide historical auto wrapper sessions (session-{ts}-{uuid8}), with hidden count tip"""
        routes = {
            ("GET", "/sessions"): FakeResponse(
                200,
                {
                    "sessions": [
                        {"session_id": "ses_e5927a55cffeVhENVfsb3khjef", "title": "真实会话"},
                        {"session_id": "session-1793805121-1705bdaa", "title": "包装会话"},
                        {"session_id": "session-1793805122", "title": "旧格式自动会话"},
                    ],
                    "total": 3,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "list"])
        assert result.exit_code == 0
        assert "ses_e5927a55cffeVhENVfsb3khjef" in result.output
        assert "session-1793805121" not in result.output
        assert "session-1793805122" not in result.output
        assert "2 auto sessions hidden" in result.output

    def test_session_list_hides_internal_sessions(self, monkeypatch, mock_client):
        """Default hide internal sessions (non-opencode native format): manual-adds-*, ses_agentstore_*, etc."""
        routes = {
            ("GET", "/sessions"): FakeResponse(
                200,
                {
                    "sessions": [
                        {"session_id": "ses_e5927a55cffeVhENVfsb3khjef", "title": "真实会话"},
                        {"session_id": "manual-adds-20261104", "title": "每日聚合"},
                        {"session_id": "ses_agentstore_rebuild_20261104", "title": "重建会话"},
                        {"session_id": "ses_1793930229_45edac", "title": "活跃会话"},
                    ],
                    "total": 4,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "list"])
        assert result.exit_code == 0
        assert "ses_e5927a55cffeVhENVfsb3khjef" in result.output
        assert "manual-adds-20261104" not in result.output
        assert "ses_agentstore_rebuild" not in result.output
        assert "ses_1793930229" not in result.output
        assert "hidden" in result.output
        assert "internal sessions" in result.output

    def test_session_list_shows_codex_sessions(self, monkeypatch, mock_client):
        """Codex native sessions (plain UUID ids) are first-class: shown by default alongside opencode ses_*"""
        monkeypatch.setenv("COLUMNS", "200")  # Wide terminal: 36-char UUID won't fold mid-string
        routes = {
            ("GET", "/sessions"): FakeResponse(
                200,
                {
                    "sessions": [
                        {"session_id": "ses_e5927a55cffeVhENVfsb3khjef", "title": "opencode 会话", "agent": "opencode"},
                        {
                            "session_id": "01a1f431-8996-77a3-9ca9-95cdac1bbb52",
                            "title": "codex 会话",
                            "agent": "codex",
                        },
                        {"session_id": "manual-adds-20261104", "title": "聚合会话"},
                    ],
                    "total": 3,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "list"])
        assert result.exit_code == 0
        assert "ses_e5927a55cffeVhENVfsb3khjef" in result.output
        assert "01a1f431-8996-77a3-9ca9-95cdac1bbb52" in result.output
        assert "codex" in result.output
        assert "manual-adds" not in result.output
        assert "1 internal sessions hidden" in result.output

    def test_session_list_hides_auto_and_internal(self, monkeypatch, mock_client):
        """Hide both auto wrapper sessions and internal sessions, with separate counts"""
        routes = {
            ("GET", "/sessions"): FakeResponse(
                200,
                {
                    "sessions": [
                        {"session_id": "ses_e5927a55cffeVhENVfsb3khjef", "title": "真实会话"},
                        {"session_id": "session-1793805121-1705bdaa", "title": "包装会话"},
                        {"session_id": "manual-adds-20261105", "title": "聚合会话"},
                        {"session_id": "ses_agentstore_rebuild_20261104", "title": "重建会话"},
                    ],
                    "total": 4,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "list"])
        assert result.exit_code == 0
        assert "ses_e5927a55cffeVhENVfsb3khjef" in result.output
        assert "session-1793805121" not in result.output
        assert "manual-adds" not in result.output
        assert "ses_agentstore_rebuild" not in result.output
        assert "1 auto sessions / 2 internal sessions hidden" in result.output

    def test_session_list_all_shows_all_sessions(self, monkeypatch, mock_client):
        """--all shows all sessions (including auto wrapper and internal sessions)"""
        routes = {
            ("GET", "/sessions"): FakeResponse(
                200,
                {
                    "sessions": [
                        {"session_id": "ses_e5927a55cffeVhENVfsb3khjef", "title": "真实会话"},
                        {"session_id": "session-1793805121-1705bdaa", "title": "包装会话"},
                        {"session_id": "manual-adds-20261105", "title": "聚合会话"},
                        {"session_id": "ses_1793930229_45edac", "title": "活跃会话"},
                    ],
                    "total": 4,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "list", "--all"])
        assert result.exit_code == 0
        assert "ses_e5927a55cffeVhENVfsb3khjef" in result.output
        assert "session-1793805121" in result.output
        assert "manual-adds-20261105" in result.output
        assert "ses_1793930229" in result.output
        assert "hidden" not in result.output

    def test_session_list_empty_with_hidden(self, monkeypatch, mock_client):
        """All sessions hidden: show tip"""
        routes = {
            ("GET", "/sessions"): FakeResponse(
                200,
                {
                    "sessions": [
                        {"session_id": "session-1793805121-1705bdaa", "title": "包装"},
                        {"session_id": "manual-adds-20261105", "title": "聚合"},
                    ],
                    "total": 2,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "list"])
        assert result.exit_code == 0
        assert "No sessions" in result.output
        assert "--all to show" in result.output

    def test_session_list_shows_title_column(self, monkeypatch, mock_client):
        """session list output includes name column: with title shows truncated title, without title shows (untitled)"""
        long_title = "A" * 80
        monkeypatch.setenv("COLUMNS", "200")  # Wide terminal: four columns, name column won't wrap
        routes = {
            ("GET", "/sessions"): FakeResponse(
                200,
                {
                    "sessions": [
                        {
                            "session_id": "ses_a1b2c3d4e5ffeAAAAAAAAAAAAAAA",
                            "title": "LanceDB 架构讨论",
                            "message_count": 5,
                            "created_at": 1790586297.473,
                            "updated_at": 1793767463.515,
                        },
                        {"session_id": "ses_b1b2c3d4e5ffeBBBBBBBBBBBBBBB", "title": None, "message_count": 0},
                        {"session_id": "ses_c1b2c3d4e5ffeCCCCCCCCCCCCCCC", "title": long_title, "message_count": 2},
                    ],
                    "total": 3,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "list"])
        assert result.exit_code == 0
        assert "Name" in result.output, "Header should include Name column"
        assert "LanceDB 架构讨论" in result.output
        assert "(untitled)" in result.output, "Session without meta should show placeholder"
        assert long_title[:60] in result.output, "Overlength title should truncate to 60 chars"

    def test_session_list_shows_time_columns(self, monkeypatch, mock_client):
        """session list output includes Created/Updated columns: epoch formatted, missing shows '-'"""
        routes = {
            ("GET", "/sessions"): FakeResponse(
                200,
                {
                    "sessions": [
                        {
                            "session_id": "ses_a1b2c3d4e5ffeAAAAAAAAAAAAAAA",
                            "title": "t",
                            "created_at": 1790586297.473,
                            "updated_at": 1793767463.515,
                        },
                        {
                            "session_id": "ses_b1b2c3d4e5ffeBBBBBBBBBBBBBBB",
                            "title": "t2",
                        },  # Existing sessions without time fields
                    ],
                    "total": 2,
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "list"])
        assert result.exit_code == 0
        assert "Created" in result.output and "Updated" in result.output, "Header should include time columns"
        from datetime import datetime

        assert datetime.fromtimestamp(1790586297.473).strftime("%Y-%m-%d %H:%M") in result.output
        assert "-" in result.output, "Missing time field should show placeholder"

    def test_session_show_escapes_markup_in_content(self, monkeypatch, mock_client):
        """Chat text with bracket fragments ([/pdf], [x, [b]..[/b]) must render
        literally -- pre-fix a stray closing tag raised MarkupError and cut off
        the whole session listing (2026-12-12 finding)."""
        routes = {
            ("GET", "/sessions/ses_x"): FakeResponse(
                200,
                {
                    "messages": [
                        {"role": "user", "content": "read [b]this[/b] then [unclosed"},
                        {"role": "assistant", "content": "done [/pdf] ok"},
                    ]
                },
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "show", "ses_x"])
        assert result.exit_code == 0  # pre-fix: MarkupError -> exit_code != 0
        assert "[b]this[/b]" in result.output  # literal, not styled away
        assert "[unclosed" in result.output
        assert "done [/pdf] ok" in result.output  # message AFTER the toxic one still visible

    def test_session_show_truncate_note_keeps_length_and_escapes(self, monkeypatch, mock_client):
        """Truncate path: content escaped, [total N chars] note visible -- pre-fix
        the note's brackets were silently swallowed as a fake tag (length lost)."""
        routes = {
            ("GET", "/sessions/ses_t"): FakeResponse(
                200,
                {"messages": [{"role": "user", "content": "[x] " + "a" * 50}]},
            )
        }
        monkeypatch.setattr("agentstore_cli.commands.session.Client", mock_client(routes))
        result = runner.invoke(app, ["session", "show", "ses_t", "-t", "10"])
        assert result.exit_code == 0
        assert "[x] aaaaaa" in result.output  # escaped bracket renders literally
        assert "[total 54 chars]" in result.output


def test_mem_add_prints_memory_id(monkeypatch, mock_client):
    """Plan A: add output includes memory UUID (no longer just session_id)"""
    routes = {
        ("POST", "/v3/memories/add/"): FakeResponse(
            200,
            {
                "results": [{"id": "abc-uuid-1", "memory": "x"}],
                "memories_created": 1,
                "session_id": "s1",
                "session_path": "s3://x",
            },
        )
    }
    monkeypatch.setattr("agentstore_cli.commands.mem.Client", mock_client(routes))
    result = runner.invoke(app, ["mem", "add", "验证 ID 输出"])
    assert result.exit_code == 0
    assert "abc-uuid-1" in result.output


class TestFmtIsoLocal:
    def test_utc_iso_converts_to_local(self):
        """UTC ISO should be converted to local timezone display (pre-fix raw slicing gave 8-hour offset)"""
        from datetime import datetime

        from agentstore_cli.commands.mem import _fmt_iso_local

        iso = "2026-11-05T01:11:22.123456+00:00"
        expected = datetime(2026, 11, 5, 1, 11, 22, tzinfo=UTC).astimezone().strftime("%m-%d %H:%M")
        assert (
            _fmt_iso_local(iso) == expected
        )  # Self-consistent with local timezone (+0800 machine should be 11-05 09:11)

    def test_bad_input_degrades(self):
        from agentstore_cli.commands.mem import _fmt_iso_local

        assert _fmt_iso_local("") == ""
        assert _fmt_iso_local("not-a-date") == "-date"


class TestClientTimeoutPassthrough:
    def test_get_without_timeout_keeps_client_default(self, monkeypatch):
        """Regression: httpx request-level timeout=None means DISABLE, not 'client
        default' -- get() must omit the kwarg entirely when no override is given."""
        import httpx

        from agentstore_cli.client import Client

        seen = {}

        real_request = httpx.Client.request

        def spy(self, method, url, **kwargs):
            seen.update(kwargs)
            return httpx.Response(200, json={})

        monkeypatch.setattr(httpx.Client, "request", spy)
        c = Client(url="http://127.0.0.1:1")
        c.get("/x")
        assert type(seen.get("timeout")).__name__ == "UseClientDefault", (
            "default path must resolve to the client default (explicit None would disable it)"
        )
        c.get("/x", timeout=120.0)
        assert seen.get("timeout") == 120.0, "explicit override must be passed through"
        monkeypatch.setattr(httpx.Client, "request", real_request)
