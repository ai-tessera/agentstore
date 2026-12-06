"""Episode consolidation API integration tests (p6): endpoint → consolidate → search → replay data source

Local storage + qdrant + fastembed offline; LLM via monkeypatch (deterministic).
Lifespan uses TestClient context manager to trigger (consolidation service starts in lifespan).
"""

import json
import os
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

import api_server
from api_server import app

STORAGE_ROOT = Path("/tmp/agentstore-test-data")

FAKE_EXPORT = {
    "info": {"id": "ses_api", "directory": "/work/apitest", "time": {"updated": 1_700_000_000_000}},
    "messages": [
        {"info": {"role": "user"}, "parts": [{"type": "text", "text": "排查网关超时"}]},
        {
            "info": {"role": "assistant"},
            "parts": [
                {
                    "type": "tool",
                    "tool": "bash",
                    "state": {"status": "error", "input": {"command": "curl /v1/chat"}, "error": "504 Gateway Timeout"},
                },
                {"type": "text", "text": "连续 3 次 504 后网关切换了备用通道，问题解决"},
            ],
        },
    ],
}

FAKE_LLM = json.dumps(
    [
        {
            "goal": "排查网关 504 超时",
            "outcome": "成功：连续 3 次 504 Gateway Timeout 后自动切换备用通道恢复",
            "lesson": "504 连超 3 次先确认备用通道切换是否生效",
        }
    ],
    ensure_ascii=False,
)


def _seed_local_session(sid: str):
    """Seed fake session export.json + cursor into local test storage"""
    sdir = STORAGE_ROOT / "sessions" / "default" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    export = dict(FAKE_EXPORT)
    export["info"] = {**FAKE_EXPORT["info"], "id": sid}
    (sdir / "export.json").write_text(json.dumps(export, ensure_ascii=False), encoding="utf-8")
    cursor_path = STORAGE_ROOT / "sync" / "cursor.json"
    cursor_path.parent.mkdir(parents=True, exist_ok=True)
    cursor = json.loads(cursor_path.read_text()) if cursor_path.exists() else {}
    cursor[sid] = {"updated": 1_700_000_000_000, "messages": 2, "synced_at": 1.0}
    cursor_path.write_text(json.dumps(cursor), encoding="utf-8")


class TestConsolidationApi:
    def test_trigger_status_episodes_search(self, monkeypatch):
        # Deterministic early-sorting sid: ! (ASCII 33) < - (45) < _ (95) —
        # guarantees ses!* sorts before all ses-meta-* and ses_* stale cursor entries
        # that accumulate across runs (batch_size=2 starvation fix, 2026-11-24)
        # ! (ASCII 33) < - (45) ensures sort-first regardless of stale cursor entries
        sid = f"ses!00000000{uuid.uuid4().hex[:8]}"
        with TestClient(app) as client:
            # lifespan started consolidation service; LLM stubbed with canned output
            # (test_config.yaml sets consolidation.auto=false: idle loop off, no race with manual trigger)
            assert api_server._consolidation_service is not None
            monkeypatch.setattr(api_server._consolidation_service, "_call_llm", lambda prompt: FAKE_LLM)
            monkeypatch.setattr(
                api_server._consolidation_service._service,
                "_suggest_tags",
                lambda texts: [[] for _ in texts],
            )
            _seed_local_session(sid)

            # async trigger: returns started immediately
            resp = client.post("/consolidate/trigger")
            assert resp.status_code == 200
            assert resp.json()["started"] is True, f"trigger rejected: {resp.json()}"

            # poll status until this round completes (server runs in background)
            deadline = time.time() + 120
            while time.time() < deadline:
                st = client.get("/consolidate/status").json()
                if not st.get("running"):
                    break
                time.sleep(0.5)
            else:
                pytest.fail("consolidation round not completed within 120s")

            # status reflects consolidation results and trigger source
            assert st["by_status"].get("done", 0) >= 1
            assert st["totals"]["episodes"] >= 1
            assert st.get("last_trigger") == "manual"

            # replay data source: get episodes by session
            resp = client.get(f"/sessions/{sid}/episodes", params={"user_id": "default"})
            assert resp.status_code == 200
            eps = resp.json()["episodes"]
            assert len(eps) == 1
            assert eps[0]["goal"] == "排查网关 504 超时"
            assert eps[0]["lesson"].startswith("504 连超 3 次")
            assert any("export.json" in ref for ref in eps[0]["refs"])

            # unified collection mixed recall: type=episode hit by semantic search
            hits = client.post(
                "/v3/memories/search/",
                json={
                    "query": "网关 504 超时怎么解决的",
                    "user_id": "default",
                    "top_k": 5,
                },
            ).json()["results"]
            ep_hits = [h for h in hits if (h.get("metadata") or {}).get("type") == "episode"]
            assert ep_hits, "episodes should be found by semantic search"
            assert "504 Gateway Timeout" in ep_hits[0]["memory"]  # error code verbatim in narrative

    def test_trigger_rejects_when_running(self):
        """Trigger in progress → started=false with progress info (re-entrancy guard)"""
        with TestClient(app) as client:
            svc = api_server._consolidation_service
            assert svc is not None
            fake_progress = {
                "trigger": "auto",
                "phase": "episodes",
                "session_id": "ses_x",
                "processed": 1,
                "total": 3,
                "started_at": time.time(),
            }
            svc._progress = fake_progress
            try:
                resp = client.post("/consolidate/trigger")
                assert resp.status_code == 200
                d = resp.json()
                assert d["started"] is False
                assert d["progress"]["phase"] == "episodes"
                # status exposes running progress
                st = client.get("/consolidate/status").json()
                assert st["running"]["trigger"] == "auto"
                assert st["running"]["processed"] == 1
            finally:
                svc._progress = None
