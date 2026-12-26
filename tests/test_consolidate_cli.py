"""consolidate status/trigger and session replay CLI tests (mock Client)"""

import pytest
from typer.testing import CliRunner

from agentstore_cli.main import app

runner = CliRunner()

_BASE_STATUS = {
    "enabled": True,
    "pending": 3,
    "by_status": {"done": 5, "failed": 1, "retry": 1},
    "totals": {"runs": 4, "episodes": 9},
    "last_run": 1792900000.0,
    "last_trigger": "auto",
    "next_run": "约 300s 后（若无新活动）",
    "failures": [{"session_id": "ses_bad", "status": "failed", "retries": 3}],
}


@pytest.fixture
def mock_client(monkeypatch):
    calls = []

    class FakeClient:
        status_calls = 0  # class attr: shared across multiple invoke() calls within same test

        def __init__(self, url=None, timeout=30.0):
            pass

        def get(self, path, **params):
            calls.append(("GET", path, params))

            class R:
                status_code = 200

                def json(inner):
                    if path == "/consolidate/status":
                        FakeClient.status_calls += 1
                        # trigger polling sequence: baseline → in-progress → done
                        if FakeClient.status_calls == 2:
                            return {
                                **_BASE_STATUS,
                                "running": {
                                    "trigger": "manual",
                                    "phase": "episodes",
                                    "session_id": "ses_a",
                                    "processed": 1,
                                    "total": 2,
                                    "started_at": 1792900000.0,
                                },
                            }
                        if FakeClient.status_calls >= 3:
                            return {**_BASE_STATUS, "totals": {"runs": 5, "episodes": 12}}
                        return _BASE_STATUS
                    if path.endswith("/episodes"):
                        if "with_ep" in path:
                            return {
                                "session_id": "ses_with_ep",
                                "total": 1,
                                "episodes": [
                                    {
                                        "goal": "修 401",
                                        "outcome": "成功：移走遗留配置",
                                        "lesson": "401 先查目录树",
                                        "scene": "/work/proj",
                                        "occurred_at": 1792900000.0,
                                        "episode_index": 0,
                                        "refs": ["s3://b/sessions/default/ses_with_ep/export.json"],
                                    }
                                ],
                            }
                        return {"session_id": "ses_plain", "episodes": [], "total": 0}
                    # /sessions/{sid}
                    return {
                        "session_id": "ses_plain",
                        "messages": [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "在的"}],
                    }

            return R()

        def post(self, path, json=None):
            calls.append(("POST", path, json))

            class R:
                status_code = 200

                def json(self):
                    if path == "/consolidate/trigger":
                        return {"started": True}
                    if path == "/consolidate/retry":
                        if (json or {}).get("immediate"):
                            return {"reset": 1, "sids": ["ses_bad"], "triggered": True}
                        return {"reset": 2, "sids": ["ses_a", "ses_b"]}
                    if path == "/consolidate/gc":
                        return {
                            "dry_run": True,
                            "rules_pruned": {},
                            "tasks_pruned": {},
                            "s3_budget_exceeded": True,
                        }
                    return {}

            return R()

        def close(self):
            pass

    monkeypatch.setattr("agentstore_cli.commands.consolidate.Client", FakeClient)
    monkeypatch.setattr("agentstore_cli.commands.session.Client", FakeClient)
    return calls


class TestConsolidateStatus:
    def test_status_renders(self, mock_client):
        result = runner.invoke(app, ["consolidate", "status"])
        assert result.exit_code == 0
        assert "Pending: 3" in result.output
        assert "Done: 5" in result.output
        assert "Cumulative: 4 rounds / 9 episodes" in result.output
        assert "ses_bad" in result.output  # failure list
        assert "auto" in result.output  # last_trigger=auto

    def test_status_shows_s3_budget_pause(self, mock_client, monkeypatch):
        monkeypatch.setitem(
            _BASE_STATUS,
            "s3_budget",
            {
                "limits": {"ops": 30000, "bytes": 3 * 1024**3},
                "today": {"ops": 30001, "bytes": 0},
                "exceeded": True,
                "exceeded_dimensions": ["ops"],
                "paused": ["session_backup", "consolidation_auto"],
                "manual_override": True,
                "resets_at": "2026-11-13T00:00:00Z",
            },
        )
        result = runner.invoke(app, ["consolidate", "status"], env={"COLUMNS": "200"})
        assert result.exit_code == 0
        assert "S3 budget exceeded (ops)" in result.output
        assert "manual trigger/retry still allowed" in result.output

    def test_status_renders_running(self, mock_client):
        # second status call returns running progress (shares same mock sequence as trigger polling)
        runner.invoke(app, ["consolidate", "status"])  # 1st: baseline
        result = runner.invoke(app, ["consolidate", "status"])  # 2nd: running
        assert result.exit_code == 0
        assert "Consolidating" in result.output
        assert "manual" in result.output
        assert "ses_a" in result.output


class TestConsolidateTrigger:
    def test_trigger_polls_until_done(self, mock_client):
        result = runner.invoke(app, ["consolidate", "trigger", "--interval", "0"])
        assert result.exit_code == 0
        assert ("POST", "/consolidate/trigger", None) in mock_client
        assert "triggered" in result.output
        assert "episode extraction 1/2" in result.output  # polling shows progress
        assert "ses_a" in result.output
        assert "3 new episodes" in result.output  # 12 - 9 baseline delta

    def test_trigger_no_wait(self, mock_client):
        result = runner.invoke(app, ["consolidate", "trigger", "--no-wait"])
        assert result.exit_code == 0
        assert "triggered" in result.output
        assert "Executing in background" in result.output
        # --no-wait no polling: only one baseline GET
        gets = [c for c in mock_client if c[0] == "GET"]
        assert len(gets) == 1

    def test_trigger_rejected_when_running(self, monkeypatch):
        class BusyClient:
            def __init__(self, url=None, timeout=30.0):
                pass

            def get(self, path, **p):
                class R:
                    def json(self):
                        return dict(_BASE_STATUS)

                return R()

            def post(self, path, json=None):
                class R:
                    def json(inner):
                        return {
                            "started": False,
                            "reason": "Consolidation in progress",
                            "progress": {
                                "trigger": "auto",
                                "phase": "rules",
                                "session_id": None,
                                "processed": 0,
                                "total": 0,
                                "started_at": 1792900000.0,
                            },
                        }

                return R()

            def close(self):
                pass

        monkeypatch.setattr("agentstore_cli.commands.consolidate.Client", BusyClient)
        result = runner.invoke(app, ["consolidate", "trigger"])
        assert result.exit_code == 0
        assert "Consolidation in progress" in result.output
        assert "no need to" in result.output


class TestConsolidateGC:
    def test_gc_warns_when_s3_budget_exceeded(self, mock_client):
        result = runner.invoke(app, ["consolidate", "gc"])
        assert result.exit_code == 0
        assert "S3 budget exceeded" in result.output
        assert "manual gc was allowed" in result.output


class TestConsolidateRetry:
    def test_retry_without_force(self, mock_client):
        result = runner.invoke(app, ["consolidate", "retry"])
        assert result.exit_code == 0
        assert ("POST", "/consolidate/retry", {"immediate": False}) in mock_client
        assert "Reset 2 sessions" in result.output
        assert "ses_a" in result.output
        assert "Idle loop" in result.output
        # --force off: no status baseline, no polling
        assert not [c for c in mock_client if c[0] == "GET"]

    def test_retry_force_polls_until_done(self, mock_client):
        result = runner.invoke(app, ["consolidate", "retry", "--force", "--interval", "0"])
        assert result.exit_code == 0
        assert ("POST", "/consolidate/retry", {"immediate": True}) in mock_client
        assert "Reset 1 sessions" in result.output
        assert "ses_bad" in result.output
        assert "triggered" in result.output
        assert "episode extraction 1/2" in result.output  # reuses trigger polling progress
        assert "3 new episodes" in result.output  # 12 - 9 baseline delta

    def test_retry_force_no_wait(self, mock_client):
        result = runner.invoke(app, ["consolidate", "retry", "--force", "--no-wait"])
        assert result.exit_code == 0
        assert "triggered" in result.output
        assert "Executing in background" in result.output
        gets = [c for c in mock_client if c[0] == "GET"]
        assert len(gets) == 1  # one baseline, no polling

    def test_retry_force_refused_when_running(self, monkeypatch):
        # server returns triggered=False (round in progress) → hint that subsequent rounds will pick it up, no polling
        class BusyClient:
            def __init__(self, url=None, timeout=30.0):
                pass

            def get(self, path, **p):
                class R:
                    def json(self):
                        return dict(_BASE_STATUS)

                return R()

            def post(self, path, json=None):
                class R:
                    def json(inner):
                        return {
                            "reset": 1,
                            "sids": ["ses_bad"],
                            "triggered": False,
                            "trigger_reason": "Consolidation in progress",
                            "progress": {
                                "trigger": "auto",
                                "phase": "rules",
                                "session_id": None,
                                "processed": 0,
                                "total": 0,
                                "started_at": 1792900000.0,
                            },
                        }

                return R()

            def close(self):
                pass

        monkeypatch.setattr("agentstore_cli.commands.consolidate.Client", BusyClient)
        result = runner.invoke(app, ["consolidate", "retry", "--force"])
        assert result.exit_code == 0
        assert "Reset 1 sessions" in result.output
        assert "Consolidation in progress" in result.output
        assert "picked up by subsequent rounds" in result.output


class TestSessionReplay:
    def test_replay_with_episodes(self, mock_client):
        result = runner.invoke(app, ["session", "replay", "ses_with_ep"])
        assert result.exit_code == 0
        assert "episode timeline (1 episodes)" in result.output
        assert "修 401" in result.output
        assert "Lesson: 401 先查目录树" in result.output

    def test_replay_fallback_message_timeline(self, mock_client):
        result = runner.invoke(app, ["session", "replay", "ses_plain"])
        assert result.exit_code == 0
        assert "not yet consolidated" in result.output
        assert "consolidate" in result.output  # rich line wrap may split words, loose match
        assert "message timeline" in result.output
        assert "你好" in result.output
