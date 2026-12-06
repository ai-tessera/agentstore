"""Project-scope (app_id) resolution + wiring tests (W5c A+B)"""

import json
import os
import uuid

import pytest

pytestmark = pytest.mark.integration

os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from fastapi.testclient import TestClient

from agentstore import project_id
from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.storage.factory import get_file_storage
from api_server import app


@pytest.fixture
def client():
    return TestClient(app)


_RUN = uuid.uuid4().hex[:8]  # per-run seed suffix: dev machines may run against a persistent
# store (no repo-root config.yaml -> ~/.agentstore/config.yaml wins, see api_server lifespan),
# and mem0 dedup no-ops exact re-adds -- fixed marker text can silently vanish across runs


class TestParseRemote:
    @pytest.mark.parametrize(
        "remote,expected",
        [
            ("https://github.com/owner/repo.git", "owner-repo"),
            ("https://github.com/owner/repo", "owner-repo"),
            ("git@github.com:owner/repo.git", "owner-repo"),
            ("git@github.com:owner/repo", "owner-repo"),
            ("ssh://git@github.com/owner/repo/", "owner-repo"),
            ("https://git.internal:8443/group/proj.git", "group-proj"),
            ("owner/repo", None),  # no host separator — same as plugin (regex needs two path segments)
            ("no-slash-here", None),
            ("", None),
        ],
    )
    def test_remote_forms(self, remote, expected):
        assert project_id.parse_project_from_remote(remote) == expected


class TestResolveAppId:
    def test_none_and_empty(self):
        assert project_id.resolve_app_id(None) is None
        assert project_id.resolve_app_id("") is None

    def test_fallback_basename_outside_git(self, tmp_path):
        d = tmp_path / "my-proj"
        d.mkdir()
        assert project_id.resolve_app_id(str(d)) == "my-proj"

    def test_git_toplevel_basename_without_remote(self, tmp_path):
        import subprocess

        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        sub = tmp_path / "a" / "b"
        sub.mkdir(parents=True)
        assert project_id.resolve_app_id(str(sub)) == tmp_path.name

    def test_git_remote_wins(self, tmp_path):
        import subprocess

        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(
            ["git", "-C", str(tmp_path), "remote", "add", "origin", "git@github.com:acme/widget.git"],
            check=True,
        )
        assert project_id.resolve_app_id(str(tmp_path)) == "acme-widget"

    def test_real_repo(self):
        # this repo has remote origin -> the app_id used across the whole system;
        # derive the expectation from the live remote URL (robust to repo renames/transfers)
        import re
        import subprocess

        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        url = subprocess.check_output(["git", "-C", repo, "remote", "get-url", "origin"], text=True).strip()
        m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?$", url)
        assert m, f"unparseable origin URL: {url}"
        assert project_id.resolve_app_id(repo) == f"{m.group(1)}-{m.group(2)}"


class TestInjectAppIdFilter:
    def test_empty_filters(self):
        assert MemoryService.inject_app_id_filter(None, "p") == {"AND": [{"app_id": "p"}]}

    def test_existing_and_appended(self):
        f = {"AND": [{"type": "rule"}]}
        out = MemoryService.inject_app_id_filter(f, "p")
        assert out == {"AND": [{"type": "rule"}, {"app_id": "p"}]}
        assert f == {"AND": [{"type": "rule"}]}, "input not mutated"

    def test_explicit_flat_app_id_wins(self):
        f = {"app_id": "other"}
        assert MemoryService.inject_app_id_filter(f, "p") == {"app_id": "other"}

    def test_explicit_nested_app_id_wins(self):
        f = {"AND": [{"app_id": "other"}]}
        assert MemoryService.inject_app_id_filter(f, "p") == {"AND": [{"app_id": "other"}]}


_CONFIG = """
identity:
  user_id: default
storage:
  backend: local
  local:
    path: {tmp}
vector_store:
  provider: qdrant
  qdrant:
    path: {tmp}/qdrant
llm:
  provider: openai
  config:
    model: test-model
    api_key: test-key
embedder:
  provider: fastembed
  config:
    model: test-embed
"""


def _svc(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_CONFIG.format(tmp=tmp_path / "store"))
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    monkeypatch.setattr(svc, "_storage", get_file_storage(backend="local", storage_path=str(tmp_path / "store")))
    return svc


@pytest.mark.asyncio
class TestSessionAppId:
    async def test_reverse_lookup_from_meta_directory(self, tmp_path, monkeypatch):
        import subprocess

        svc = _svc(tmp_path, monkeypatch)
        uid, _ = svc._resolve_user_id("default")
        sid = "ses_test_reverse_lookup"
        # hermetic: build a real repo whose origin parses to yanghonggang-agentstore
        # (the old hardcoded /work/agentstore only resolved on the original dev machine)
        repo = tmp_path / "proj"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:ai-tessera/agentstore.git"],
            check=True,
        )
        await svc._storage.store(f"recall/{uid}/{sid}/meta.json", json.dumps({"directory": str(repo)}))
        assert await svc.session_app_id("default", sid) == "ai-tessera-agentstore"

    async def test_missing_meta_returns_none(self, tmp_path, monkeypatch):
        svc = _svc(tmp_path, monkeypatch)
        assert await svc.session_app_id("default", "ses_no_such_session_xyz") is None

    async def test_meta_without_directory_returns_none(self, tmp_path, monkeypatch):
        svc = _svc(tmp_path, monkeypatch)
        uid, _ = svc._resolve_user_id("default")
        sid = "ses_test_no_dir"
        await svc._storage.store(f"recall/{uid}/{sid}/meta.json", json.dumps({"agent": "codex"}))
        assert await svc.session_app_id("default", sid) is None


class TestSearchEndpointScoping:
    def test_directory_param_scopes_results(self, client, tmp_path):
        import subprocess

        # hermetic: directory must be a real repo whose origin resolves to the seeded
        # app_id (hardcoded /work/agentstore only resolves on the original dev machine)
        repo = tmp_path / "proj"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:ai-tessera/agentstore.git"],
            check=True,
        )
        for app_id, marker in (
            ("ai-tessera-agentstore", "w5c-project-marker"),
            ("foreign-project", "w5c-foreign-marker"),
        ):
            resp = client.post(
                "/v3/memories/add/",
                json={
                    "messages": [{"role": "user", "content": f"w5c-scope-seed-{_RUN} {marker}"}],
                    "user_id": "default",
                    "app_id": app_id,
                    "infer": False,
                },
            )
            assert resp.status_code == 200
        resp = client.post(
            "/v3/memories/search/",
            json={
                "query": f"w5c-scope-seed-{_RUN}",
                "user_id": "default",
                "top_k": 50,
                "directory": str(repo),
            },
        )
        assert resp.status_code == 200
        texts = [r["memory"] for r in resp.json()["results"]]
        assert any("w5c-project-marker" in t for t in texts)
        assert not any("w5c-foreign-marker" in t for t in texts), "directory scope must exclude foreign app_id"

    def test_explicit_app_id_param(self, client):
        resp = client.post(
            "/v3/memories/search/",
            json={"query": f"w5c-scope-seed-{_RUN}", "user_id": "default", "top_k": 50, "app_id": "foreign-project"},
        )
        assert resp.status_code == 200
        texts = [r["memory"] for r in resp.json()["results"]]
        assert any("w5c-foreign-marker" in t for t in texts)
        assert not any("w5c-project-marker" in t for t in texts)


class TestAddEndpointScoping:
    def test_session_reverse_lookup_anchors_app_id(self, client, tmp_path):
        import subprocess
        import uuid

        run = uuid.uuid4().hex[:8]  # unique per run: /tmp test data persists, dedup skips exact re-adds
        sid = f"ses_w5c_reverse_{run}"
        # hermetic: see TestSearchEndpointScoping.test_directory_param_scopes_results
        repo = tmp_path / "proj"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:ai-tessera/agentstore.git"],
            check=True,
        )
        # Seed: first write carries directory in metadata -> meta.json anchors it
        resp = client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": f"w5c-reverse-seed-{run}"}],
                "user_id": "default",
                "session_id": sid,
                "metadata": {"directory": str(repo)},
                "infer": False,
            },
        )
        assert resp.status_code == 200
        # Second write: NO app_id/directory — server must reverse-lookup from session meta
        resp = client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": f"w5c-reverse-lookup marker {run}"}],
                "user_id": "default",
                "session_id": sid,
                "infer": False,
            },
        )
        assert resp.status_code == 200
        resp2 = client.post(
            "/v3/memories/search/",
            json={
                "query": f"w5c-reverse-lookup marker {run}",
                "user_id": "default",
                "app_id": "ai-tessera-agentstore",
            },
        )
        assert any(run in r["memory"] for r in resp2.json()["results"]), (
            "write must have anchored resolved app_id from session directory"
        )

    def test_explicit_app_id_not_overridden_by_directory(self, client):
        resp = client.post(
            "/v3/memories/add/",
            json={
                "messages": [{"role": "user", "content": "w5c-explicit-wins marker"}],
                "user_id": "default",
                "app_id": "explicit-proj",
                "directory": "/work/agentstore",
                "infer": False,
            },
        )
        assert resp.status_code == 200
        resp2 = client.post(
            "/v3/memories/search/",
            json={"query": "w5c-explicit-wins", "user_id": "default", "app_id": "explicit-proj"},
        )
        assert any("w5c-explicit-wins" in r["memory"] for r in resp2.json()["results"])
