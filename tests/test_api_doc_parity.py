"""Docs ↔ API parity gate: every FastAPI route must be documented in both
`docs/en/user/api.md` and `docs/zh/user/api.md` (and every documented endpoint must
still exist in code).

Why this exists: `POST /consolidate/gc` shipped in code but never appeared in api.md
(found by manual audit 2026-11-12). Swagger UI stays correct automatically (generated
from the app); the hand-written reference does not — so machine-diff the two.
"""

import os
import re
from pathlib import Path

# Set test config path (before importing app) — same pattern as test_api.py
os.environ["AGENTSTORE_CONFIG"] = os.path.join(os.path.dirname(__file__), "test_config.yaml")

from fastapi.routing import APIRoute

from api_server import app

API_DOCS = [
    Path(__file__).resolve().parent.parent / "docs" / "en" / "user" / "api.md",
    Path(__file__).resolve().parent.parent / "docs" / "zh" / "user" / "api.md",
]

_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH"}

# Infrastructure routes that need no user-facing documentation
APP_ALLOWLIST = {
    ("GET", "/openapi.json"),
    ("GET", "/docs"),
    ("GET", "/docs/oauth2-redirect"),
    ("GET", "/redoc"),
}

# Documented endpoints that are not literal app routes (aliases, mem0-SDK compat
# spellings served via redirect, or prose-level shorthand)
DOC_ALLOWLIST: set[tuple[str, str]] = set()


def _norm(path: str) -> str:
    """Normalize a path for comparison: param names → {}, strip trailing slash (keep root)."""
    p = re.sub(r"\{[^}]+\}", "{}", path)
    return p.rstrip("/") or "/"


def _norm_doc_path(path: str) -> str:
    """Doc tokens may carry query strings / optional markers (`/tasks/active[?scene=...]`,
    `/artifacts?user_id=...`) — strip everything from `?` or `[` onward before normalizing."""
    p = re.split(r"[?[]", path, maxsplit=1)[0]
    return _norm(p)


def _app_endpoints() -> set[tuple[str, str]]:
    """(method, normalized path) for every APIRoute; Mounts (e.g. /mcp) and StaticFiles excluded."""
    endpoints = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue  # /mcp Mount (documented in api.md §6), static assets, etc.
        for method in route.methods or ():
            if method in _METHODS:
                endpoints.add((method, _norm(route.path)))
    return endpoints


def _doc_endpoints(path: Path) -> set[tuple[str, str]]:
    """(method, normalized path) extracted from every `METHOD /path` token in an API doc."""
    text = path.read_text(encoding="utf-8")
    found = set()
    for m in re.finditer(r"\b(GET|POST|PUT|DELETE|PATCH)\s+(/[^\s|)`]+)", text):
        found.add((m.group(1), _norm_doc_path(m.group(2))))
    return found


def test_every_route_is_documented():
    """Code → docs: no route ships undocumented"""
    for doc in API_DOCS:
        undocumented = _app_endpoints() - APP_ALLOWLIST - _doc_endpoints(doc)
        assert not undocumented, (
            f"{len(undocumented)} route(s) missing from {doc} "
            f"(add to the endpoint table or APP_ALLOWLIST): {sorted(undocumented)}"
        )


def test_every_documented_endpoint_exists():
    """Docs → code: no stale endpoint survives in the reference"""
    for doc in API_DOCS:
        stale = _doc_endpoints(doc) - DOC_ALLOWLIST - _app_endpoints()
        assert not stale, (
            f"{len(stale)} endpoint(s) documented in {doc} but not in the app "
            f"(remove from doc or add to DOC_ALLOWLIST): {sorted(stale)}"
        )
