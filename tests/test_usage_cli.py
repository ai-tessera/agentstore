"""usage CLI tests (F14): normal render, old-server 404 hint, HTTP error passthrough, budget flag"""

from typer.testing import CliRunner

from agentstore_cli.main import app

runner = CliRunner()

_PAYLOAD = {
    "today": "2026-11-12",
    "limit": 2000000,
    "exceeded": False,
    "totals": {"prompt": 12345, "completion": 2345, "total": 14690},
    "by_scope": {
        "episodes": {"prompt": 10000, "completion": 2000, "total": 12000},
        "tags": {"prompt": 2345, "completion": 345, "total": 2690},
    },
    "days": [
        {"date": "2026-11-12", "prompt": 12345, "completion": 2345, "total": 14690},
        {"date": "2026-11-11", "prompt": 500, "completion": 100, "total": 600},
    ],
}


def _client_class(status=200, payload=None):
    class FakeClient:
        def __init__(self, url=None, timeout=30.0):
            pass

        def get(self, path, **params):
            assert path == "/usage"

            class R:
                status_code = status

                def json(self):
                    return payload if payload is not None else {"detail": "Not Found"}

                @property
                def text(self):
                    return str(self.json())

            return R()

    return FakeClient


def _patch(monkeypatch, status=200, payload=None):
    monkeypatch.setattr("agentstore_cli.commands.usage.Client", _client_class(status, payload or _PAYLOAD))


def test_usage_renders_today_scopes_and_history(monkeypatch):
    _patch(monkeypatch)
    result = runner.invoke(app, ["usage"])
    assert result.exit_code == 0
    assert "2026-11-12" in result.output
    assert "14,690" in result.output
    assert "episodes" in result.output and "tags" in result.output
    assert "2,000,000/day" in result.output
    assert "EXCEEDED" not in result.output


def test_usage_404_hints_restart(monkeypatch):
    """Old server (pre-F14) has no /usage route — CLI must fail with an actionable hint,
    not silently render the {"detail": "Not Found"} body as zeroed data."""
    _patch(monkeypatch, status=404)
    result = runner.invoke(app, ["usage"])
    assert result.exit_code == 1
    assert "restart" in result.output


def test_usage_http_error_passthrough(monkeypatch):
    _patch(monkeypatch, status=500, payload={"detail": "boom"})
    result = runner.invoke(app, ["usage"])
    assert result.exit_code == 1
    assert "HTTP 500" in result.output and "boom" in result.output


def test_usage_exceeded_flag_shown(monkeypatch):
    payload = {**_PAYLOAD, "exceeded": True}
    _patch(monkeypatch, payload=payload)
    result = runner.invoke(app, ["usage"])
    assert result.exit_code == 0
    assert "EXCEEDED" in result.output


def test_usage_unlimited_budget_line(monkeypatch):
    payload = {**_PAYLOAD, "limit": 0}
    _patch(monkeypatch, payload=payload)
    result = runner.invoke(app, ["usage"])
    assert result.exit_code == 0
    assert "unlimited" in result.output


def test_usage_s3_budget_banner(monkeypatch):
    payload = {
        **_PAYLOAD,
        "s3_budget": {
            "limits": {"ops": 30000, "bytes": 3 * 1024**3},
            "today": {"ops": 30001, "bytes": 2 * 1024**3},
            "exceeded": True,
            "exceeded_dimensions": ["ops"],
            "paused": ["session_backup", "consolidation_auto"],
            "manual_override": True,
            "resets_at": "2026-11-13T00:00:00Z",
        },
    }
    _patch(monkeypatch, payload=payload)
    result = runner.invoke(app, ["usage"])
    assert result.exit_code == 0
    assert "S3 budget:" in result.output
    assert "30,001/30,000" in result.output
    assert "EXCEEDED (ops)" in result.output
    assert "manual operations still allowed" in result.output


_S3_DAY_TODAY = {
    "date": "2026-11-12",
    "total_ops": 10,
    "total_bytes": 2048,
    "by_op": {
        "get": {"count": 8, "bytes": 2048},
        "put": {"count": 2, "bytes": 0},
        "del": {"count": 0, "bytes": 0},
        "list": {"count": 0, "bytes": 0},
        "head": {"count": 0, "bytes": 0},
        "copy": {"count": 0, "bytes": 0},
    },
}

_S3_PAYLOAD = {
    **_PAYLOAD,
    "s3": {
        "total_ops": 10,
        "total_bytes": 2048,
        "by_op": _S3_DAY_TODAY["by_op"],
        "by_scope": {},
    },
    "s3_days": [
        _S3_DAY_TODAY,
        {
            "date": "2026-11-11",
            "total_ops": 5,
            "total_bytes": 3221225472,
            "by_op": {
                "get": {"count": 5, "bytes": 3221225472},
                "put": {"count": 0, "bytes": 0},
                "del": {"count": 0, "bytes": 0},
                "list": {"count": 0, "bytes": 0},
                "head": {"count": 0, "bytes": 0},
                "copy": {"count": 0, "bytes": 0},
            },
        },
    ],
}


def test_usage_s3_daily_history_table(monkeypatch):
    """--s3 daily history: one row per date, all op columns always shown (zeros
    included, per user decision 2026-12-01), GB formatting for large byte counts.
    COLUMNS=200: rich wraps cells at the default 80-col test terminal, splitting
    the "count / bytes" strings; assert against the wide-terminal contract."""
    _patch(monkeypatch, payload=_S3_PAYLOAD)
    result = runner.invoke(app, ["usage", "--s3"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    assert "2026-11-12" in result.output and "2026-11-11" in result.output
    assert "3.0 GB" in result.output  # 3221225472 bytes via new GB tier
    for op in ("get", "put", "del", "list", "head", "copy"):
        assert op in result.output  # zero-op columns are NOT omitted
    assert "0 / 0 B" in result.output  # zero cells rendered as count / bytes


def test_usage_s3_no_history_table_when_single_day(monkeypatch):
    """Only today in s3_days -> history table skipped (consistent with token history)"""
    payload = {**_S3_PAYLOAD, "s3_days": [_S3_DAY_TODAY]}
    _patch(monkeypatch, payload=payload)
    result = runner.invoke(app, ["usage", "--s3"])
    assert result.exit_code == 0
    assert "Total ops" not in result.output


def test_fmt_bytes_tiers():
    from agentstore_cli.commands.usage import _fmt_bytes

    assert _fmt_bytes(0) == "0 B"
    assert _fmt_bytes(512) == "512 B"
    assert _fmt_bytes(2048) == "2.0 KB"
    assert _fmt_bytes(5 * 1048576) == "5.0 MB"
    assert _fmt_bytes(3 * 1073741824) == "3.0 GB"
    assert _fmt_bytes(2 * 1099511627776) == "2.0 TB"
