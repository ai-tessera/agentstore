#!/usr/bin/env python3
"""AgentStore REST API Server

FastAPI HTTP gateway, exposing MemoryService's 7 methods as REST API.
REST paths are compatible with the Mem0 v3 Platform API subset, while providing AgentStore extension endpoints.

Listens on 127.0.0.1:8080 only, not exposed to public/LAN.

Usage:
    source /work/agentstore/exports
    source /work/agentstore/.venv/bin/activate
    python api_server.py

    # or start with uvicorn
    uvicorn api_server:app --host 127.0.0.1 --port 8080
"""

import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from agentstore.llm_client import AgentStoreConfig  # noqa: E402
from agentstore.memory_service import MemoryService
from agentstore.mime_map import mime_type  # noqa: E402
from agentstore.models import (
    AddMessagesRequest,
    ImportKnowledgeRequest,
    SaveArtifactRequest,
    SearchRequest,
    UpdateArtifactRequest,
)

logger = logging.getLogger(__name__)

# ==============================================================================
# Global initialization
# ==============================================================================

# MCP Server needs the FastAPI lifespan to start the session manager (task group),
# otherwise mounted MCP tool calls will error with "Task group is not initialized"
# Note: session_manager is only created after calling streamable_http_app() (lazy init)
# MCP Server needs the FastAPI lifespan to start the session manager (task group),
# otherwise mounted MCP tool calls will error with "Task group is not initialized"
# Note: session_manager.run() is an async generator context manager,
# must stay active via AsyncExitStack, cannot simply __aenter__
from contextlib import AsyncExitStack, asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI lifespan: initialize MCP session manager + MemoryService on startup"""
    async with AsyncExitStack() as stack:
        # 1. Create MCP app and mount (triggers session_manager lazy init)
        try:
            from mcp_server import get_mcp_app
            from mcp_server import server as mcp_server_instance

            mcp_app = get_mcp_app()
            app.mount("/mcp", mcp_app)
            logger.info("MCP Server mounted at /mcp")

            # 2. Start session manager's task group and keep it alive via AsyncExitStack
            mcp_session_manager = mcp_server_instance.session_manager
            await stack.enter_async_context(mcp_session_manager.run())
            logger.info("MCP session manager started")
        except Exception as e:
            logger.warning(f"MCP Server mount failed ({e}), REST API only")

        # 3. Initialize MemoryService. The LanceDB metrics recorder must be installed
        # BEFORE the first store is created (a recorder registered after connect/
        # open_table observes nothing - verified on lancedb 0.41.0), otherwise the
        # vectors S3 scope stays empty forever.
        from agentstore.usage import register_lancedb_metrics

        register_lancedb_metrics()
        await get_service()
        logger.info("MemoryService initialized")

        # 3b. Start token-usage accounting (F14) and attach to the memory service
        await start_usage()

        # 4. Start event sync (p3-s6, OpenCode session polling backup)
        await start_sync()

        # 5. Start consolidation service (p6, idle batch refinement)
        await start_consolidation()

        yield

        # Shut down consolidation service and event sync
        await stop_consolidation()
        await stop_sync()
        await stop_usage()


# /docs uses local vendored assets (agentstore/static/swagger-ui/),
# works even when intranet/CDN (jsdelivr) is unreachable; redoc has no equivalent offline asset bundle, disabled.
# Version comes from package metadata (pyproject is the single source of truth); hardcoding
# drifted before (health reported the previous release after a rebuild).
import importlib.metadata

try:
    _APP_VERSION = importlib.metadata.version("agentstore")
except importlib.metadata.PackageNotFoundError:  # dev tree without installed dist-info
    _APP_VERSION = "dev"

app = FastAPI(title="AgentStore", version=_APP_VERSION, docs_url=None, redoc_url=None, lifespan=lifespan)
# Swagger UI 4.x (FF78 ESR compatible) only recognizes OpenAPI 3.0.x; FastAPI>=0.146 defaults to 3.1.0 and
# the constructor param was removed, only instance attribute downgrade works (officially documented usage). 3.0.2 is
# backwards compatible with all viewers.
app.openapi_version = "3.0.2"
_service: MemoryService | None = None
_sync_service = None
_consolidation_service = None
_usage_service = None


async def start_usage():
    """Start token-usage accounting (F14): shared tracker for consolidation + mem0 paths."""
    global _usage_service
    from agentstore.device_id import load_device_id
    from agentstore.usage import S3Metrics, UsageService, set_s3_recorder

    service = await get_service()
    s3 = S3Metrics(device_id=load_device_id())
    service._storage._metrics = s3
    set_s3_recorder(s3)  # lets the vector-store mirror attribute its downloads (#4 V6)
    _usage_service = UsageService(
        service._storage,
        service._config.daily_token_limit,
        s3_metrics=s3,
        daily_s3_ops_limit=service._config.daily_s3_ops_limit,
        daily_s3_bytes_limit=service._config.daily_s3_bytes_limit,
        llm_calls_per_minute_limit=service._config.llm_calls_per_minute_limit,
        llm_calls_per_session_per_minute_limit=service._config.llm_calls_per_session_per_minute_limit,
    )
    await _usage_service.start()
    service.attach_usage(_usage_service)


async def stop_usage():
    """Stop token-usage accounting (final flush)"""
    global _usage_service
    if _usage_service:
        await _usage_service.stop()
        _usage_service = None


from pathlib import Path  # noqa: E402

import agentstore  # noqa: E402

# Use agentstore package location to find assets: reliable under both repo and installed layout (__file__ relative
# layout varies)
_SWAGGER_DIR = Path(agentstore.__file__).parent / "static" / "swagger-ui"
if _SWAGGER_DIR.is_dir():
    from fastapi.staticfiles import StaticFiles

    app.mount("/static/swagger-ui", StaticFiles(directory=_SWAGGER_DIR), name="swagger-ui")


@app.get("/docs", include_in_schema=False)
async def swagger_docs():
    """Swagger UI (local assets; fallback to CDN URL when assets missing, ensures /docs never returns 500)

    no-store: after upgrade, browser must not use cached old HTML (had CDN version cached causing white screen false
    diagnosis).
    """
    from fastapi.openapi.docs import get_swagger_ui_html

    kwargs = {}
    if _SWAGGER_DIR.is_dir():
        # fastapi>=0.146 uses swagger_js_url/swagger_css_url parameter names
        kwargs = {
            "swagger_js_url": "/static/swagger-ui/swagger-ui-bundle.js",
            "swagger_css_url": "/static/swagger-ui/swagger-ui.css",
            "swagger_favicon_url": "/static/swagger-ui/favicon-32x32.png",
        }
    resp = get_swagger_ui_html(openapi_url="/openapi.json", title="AgentStore - Swagger UI", **kwargs)
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def get_service() -> MemoryService:
    """Get or initialize MemoryService (singleton)"""
    global _service
    if _service is None:
        # Config search order: $AGENTSTORE_CONFIG > ~/.agentstore/config.yaml > ./config.yaml > test config
        config_path = os.getenv("AGENTSTORE_CONFIG", "")
        if not config_path or not os.path.exists(config_path):
            user_cfg = os.path.expanduser("~/.agentstore/config.yaml")
            if os.path.exists(user_cfg):
                config_path = user_cfg
        if not config_path or not os.path.exists(config_path):
            config_path = "config.yaml"
        if not os.path.exists(config_path):
            config_path = os.path.join(os.path.dirname(__file__), "tests", "test_config.yaml")
        config = AgentStoreConfig(config_path)
        _service = MemoryService(config)
        await _service.init()
    return _service


async def start_sync():
    """Start event sync (p3-s6)"""
    global _sync_service
    from agentstore.sync_service import SyncService

    service = await get_service()
    _sync_service = SyncService(
        service._config, service._storage, service._canonical_user_id, usage_service=_usage_service
    )
    _sync_service.start()


async def stop_sync():
    """Stop event sync"""
    global _sync_service
    if _sync_service:
        await _sync_service.stop()
        _sync_service = None


async def start_consolidation():
    """Start consolidation service (p6)"""
    global _consolidation_service
    from agentstore.consolidation_service import ConsolidationService

    service = await get_service()
    _consolidation_service = ConsolidationService(service._config, service)
    _consolidation_service.start()


async def stop_consolidation():
    """Stop consolidation service"""
    global _consolidation_service
    if _consolidation_service:
        await _consolidation_service.stop()
        _consolidation_service = None


# ==============================================================================
# Mem0 v3 compatible endpoints
# ==============================================================================


def _extract_user_id(filters: dict) -> str | None:
    """Extract user_id from Mem0 v3 filters

    Supports two forms:
    - Flat: {"user_id": "u1"}
    - Nested: {"AND": [{"user_id": "u1"}, ...]} / {"OR": [{...}, ...]}
    """
    if not isinstance(filters, dict):
        return None
    if "user_id" in filters:
        return filters["user_id"]
    for key in ("AND", "OR", "and", "or"):
        clauses = filters.get(key)
        if isinstance(clauses, list):
            for clause in clauses:
                found = _extract_user_id(clause)
                if found:
                    return found
    return None


# mem0 filters protocol: leaf values are scalars, or operator dicts ({"created_at": {"gte": ...}});
# AND/OR/NOT are condition arrays. Other nested forms (e.g. {"metadata": {"type": "rule"}}) are invalid,
# passing through to upstream would throw a bare 500 (F6 #17) — boundary validate to 400.
_FILTER_OPS = {"in", "nin", "eq", "ne", "gt", "gte", "lt", "lte", "contains", "icontains", "not"}
_FILTER_COMBINATORS = {"AND", "OR", "NOT", "and", "or", "not"}


def _validate_filters(filters: dict, path: str = "filters") -> None:
    if not isinstance(filters, dict):
        raise HTTPException(status_code=400, detail=f"{path} must be an object")
    for key, value in filters.items():
        if key in _FILTER_COMBINATORS:
            if not isinstance(value, list) or not all(isinstance(c, dict) for c in value):
                raise HTTPException(status_code=400, detail=f"{path}.{key} must be an array of condition objects")
            for clause in value:
                _validate_filters(clause, f"{path}.{key}")
        elif isinstance(value, dict):
            bad = set(value) - _FILTER_OPS
            if bad:
                raise HTTPException(
                    status_code=400,
                    detail=f"{path}.{key} contains unsupported nested keys {sorted(bad)}; "
                    f'field filtering should be flattened to top-level (e.g. {{"type": "rule"}}), nested only supports operators {sorted(_FILTER_OPS)}',
                )
        elif not isinstance(value, (str, int, float, bool)):
            raise HTTPException(status_code=400, detail=f"{path}.{key} value must be a scalar or operator object")


@app.post("/v3/memories/add/")
async def add_memories(req: AddMessagesRequest):
    """Write session messages + refine memories (Mem0 v3 compatible)"""
    service = await get_service()
    try:
        # mem0 SDK has no top-level session_id param — plugin puts session_id inside metadata.
        # If top-level is missing, extract from metadata to avoid auto-generating unrelated sessions.
        session_id = req.session_id
        if not session_id and req.metadata:
            session_id = req.metadata.get("session_id")
        # Project scope resolution: explicit app_id > directory-resolved > session's stored directory
        app_id = req.app_id
        if not app_id and req.directory:
            from agentstore.project_id import resolve_app_id

            app_id = resolve_app_id(req.directory)
        if not app_id and session_id:
            app_id = await service.session_app_id(req.user_id, session_id)
        result = await service.add_messages(
            messages=req.messages,
            user_id=req.user_id,
            session_id=session_id,
            infer=req.infer,
            app_id=app_id,
            agent_id=req.agent_id,
            run_id=req.run_id,
            timestamp=req.timestamp,
            tags=req.tags,
            request_metadata=req.metadata,
        )
    except RuntimeError as e:
        # Migration gate rejects write (lock/tombstone) → 409 Conflict + readable reason (not bare 500)
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        # LLM gateway rejection/upstream failure etc. → 502 + readable reason (avoid uvicorn bare 500 plaintext,
        # CLI-readable)
        logger.warning(f"add failed (upstream error): {e}")
        raise HTTPException(status_code=502, detail=str(e)[:500])
    # Mem0 v3 compatible response format (results filled with actually created memory objects — can get directly after
    # creation)
    return JSONResponse(
        {
            "results": result.get("results", []),
            "memories_created": result["memories_created"],
            "duplicates_removed": result.get("duplicates_removed", 0),
            "session_id": result["session_id"],
            "session_path": result["session_path"],
        }
    )


@app.post("/v3/memories/search/")
async def search_memories(req: SearchRequest):
    """Semantic search memories (Mem0 v3 compatible)"""
    service = await get_service()
    # user_id can be from top-level or from filters (Mem0 v3 compatible, including AND/OR nesting)
    user_id = req.user_id
    filters = req.filters or {}
    if not user_id:
        user_id = _extract_user_id(filters)
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required (top-level or in filters)")
    _validate_filters(filters)
    # Project scope: explicit app_id > directory-resolved; explicit filters clause always wins
    effective_app_id = req.app_id
    if not effective_app_id and req.directory:
        from agentstore.project_id import resolve_app_id

        effective_app_id = resolve_app_id(req.directory)
    if effective_app_id:
        filters = service.inject_app_id_filter(filters, effective_app_id)
    try:
        result = await service.search_memory(
            query=req.query,
            user_id=user_id,
            top_k=req.top_k,
            filters=filters,
            search_mode=req.search_mode,
        )
    except HTTPException:
        raise
    except Exception as e:
        # Same policy as add: upstream error → 502 + readable reason, no bare 500
        logger.warning(f"search failed (upstream error): {e}")
        raise HTTPException(status_code=502, detail=str(e)[:500])
    return JSONResponse(
        {
            "results": [item.model_dump() for item in result.results],
            "total": result.total,
        }
    )


@app.post("/v3/memories/")
async def list_memories(req: dict, request: Request):
    """List memories (Mem0 v3 compatible; page/page_size pagination — returns all when not passed, preserving existing behavior)

    Pagination params are accepted from BOTH the JSON body and URL query params: the mem0ai
    JS SDK (plugins/opencode/node_modules/mem0ai/dist/index.js:719-722) and the mem0 Python
    client send them as `?page=&page_size=` query params, and silently ignoring them caused
    a full-pool pull per paginated call (2026-12-04: the opencode plugin count probe
    page=1/page_size=1 full-pulled ~20MB on every session start). The paginated path returns
    store-native order (unspecified), not created_at ascending; the non-paginated path keeps
    the legacy created_at sort."""
    service = await get_service()
    user_id = req.get("user_id") or _extract_user_id(req.get("filters") or {})
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required (top-level or in filters)")
    # Query params take precedence over body (the SDK never sends both); either source
    # activates the paginated path. Parse to int BEFORE the truthiness check so query
    # "0" and body 0 behave identically (both -> non-paginated), and non-numeric query
    # strings fail with 400 instead of an unhandled ValueError.
    page_size = request.query_params.get("page_size") or req.get("page_size")
    page_raw = request.query_params.get("page") or req.get("page")
    try:
        page_size = int(page_size) if page_size is not None else None
        page = int(page_raw) if page_raw is not None else None
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid page/page_size")
    if page_size:
        page_size = max(1, min(page_size, 1000))
        page = max(1, page or 1)
        result = await service.list_memories_page(user_id=user_id, page=page, page_size=page_size)
        items = [item.model_dump() for item in result["results"]]
        return JSONResponse({"count": result["count"], "page": page, "page_size": page_size, "results": items})
    result = await service.get_all_memories(user_id=user_id)
    items = [item.model_dump() for item in result.results]
    return JSONResponse({"count": result.total, "results": items})


@app.get("/v1/memories/{memory_id}/")
async def get_memory(memory_id: str):
    """Get a single memory (Mem0 v1 compatible)"""
    service = await get_service()
    try:
        mem = await asyncio.to_thread(service._memory.get, memory_id)
        if mem is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        return JSONResponse(mem)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/v1/memories/{memory_id}/")
async def update_memory(memory_id: str, req: dict):
    """Update memory (Mem0 v1 compatible)"""
    service = await get_service()
    text = req.get("text") or req.get("data")
    metadata = req.get("metadata")
    try:
        result = await service.update_memory(memory_id=memory_id, text=text, metadata=metadata)
        return JSONResponse({"message": "Memory updated successfully!", "result": result})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/v1/memories/{memory_id}/")
async def delete_memory(memory_id: str):
    """Delete memory (Mem0 v1 compatible)"""
    service = await get_service()
    try:
        await service.delete_memory(memory_id)
        return JSONResponse({"message": "Memory deleted successfully!"})
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/v1/memories/")
async def delete_all_memories(
    user_id: str,
    app_id: str | None = None,
    run_id: str | None = None,
    agent_id: str | None = None,
):
    """Delete user memories, optionally narrowed by project/run/agent (Mem0 v1 deleteAll)"""
    service = await get_service()
    try:
        count = await service.delete_all_memories(
            user_id=user_id,
            app_id=app_id,
            run_id=run_id,
            agent_id=agent_id,
        )
        return JSONResponse({"message": "Memories deleted successfully!", "deleted": count})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==============================================================================
# Mem0 platform compatibility endpoints (for @agentstore/opencode-plugin to reuse mem0ai SDK)
# ==============================================================================


@app.get("/v1/ping/")
async def ping():
    """Mem0 SDK health check (AgentStore requires no auth, directly returns available)"""
    return JSONResponse({"status": "ok", "message": "AgentStore is running"})


@app.get("/v1/event/{event_id}/")
async def get_event_status(event_id: str):
    """Mem0 platform async write status compatibility stub.

    AgentStore writes are synchronous (completed on add return), no async events exist.
    Always returns completed status, serving as a fallback for the plugin's get_event_status tool.
    """
    return JSONResponse({"id": event_id, "status": "completed"})


@app.get("/v1/memories/{memory_id}/history/")
async def get_memory_history(memory_id: str):
    """Get memory change history (Mem0 v1 compatible)"""
    service = await get_service()
    try:
        history = await asyncio.to_thread(service._memory.history, memory_id=memory_id)
        return JSONResponse({"history": history})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/v1/entities/")
async def list_entities(page: int | None = None, page_size: int | None = None):
    """List user/agent/app/run entities that have memories (Mem0 v1 compatible).

    Returns the mem0 ``AllUsers`` envelope: ``count`` + ``results`` where each row
    carries ``{id, name, type, totalMemories, createdAt, updatedAt, owner}``.
    ``page``/``page_size`` are optional; omitting both preserves full-list behavior.
    """
    service = await get_service()
    try:
        groups = await service.list_entities()
        entity_types = {"users": "user", "agents": "agent", "apps": "app", "runs": "run"}
        results = [
            {
                "id": name,
                "name": name,
                "type": entity_types[group],
                "totalMemories": count,
                "createdAt": None,
                "updatedAt": None,
                "owner": "agentstore",
            }
            for group in entity_types
            for name, count in groups.get(group, {}).items()
        ]
        results.sort(key=lambda item: (item["type"], item["name"]))
        total = len(results)

        if page_size is None and page is None:
            start, end, page, page_size = 0, total, 1, total
        else:
            page = max(1, page or 1)
            page_size = max(1, min(page_size or 100, 1000))
            start = (page - 1) * page_size
            end = start + page_size
        page_results = results[start:end]
        next_page = page + 1 if end < total else None
        previous = page - 1 if page > 1 else None

        return JSONResponse(
            {
                "count": total,
                "page": page,
                "page_size": page_size,
                "results": page_results,
                "next": next_page,
                "previous": previous,
            }
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==============================================================================
# AgentStore extension endpoints
# ==============================================================================


@app.post("/sessions/{session_id}/messages")
async def save_session_messages(session_id: str, req: dict):
    """Save raw session messages (AgentStore extension)"""
    service = await get_service()
    user_id = req.get("user_id")
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id is required")
    messages = req.get("messages", [])
    result = await service.add_messages(
        messages=messages,
        user_id=user_id,
        session_id=session_id,
        infer=req.get("infer", False),
        session_created_at=req.get("session_created_at"),
        session_updated_at=req.get("session_updated_at"),
        request_metadata=req.get("metadata"),
    )
    return JSONResponse(result)


@app.get("/sessions/{session_id}")
async def get_session(session_id: str, user_id: str):
    """Get session history (AgentStore extension)"""
    service = await get_service()
    messages = await service.get_session_history(user_id, session_id)
    return JSONResponse({"session_id": session_id, "messages": messages})


@app.get("/sessions/{session_id}/episodes")
async def get_session_episodes(session_id: str, user_id: str = "default"):
    """Get episodes consolidated from a session (AgentStore extension, replay timeline data source)"""
    service = await get_service()
    episodes = await service.get_session_episodes(user_id, session_id)
    return JSONResponse({"session_id": session_id, "episodes": episodes, "total": len(episodes)})


@app.get("/sessions")
async def list_sessions(user_id: str):
    """List all user sessions (AgentStore extension)"""
    service = await get_service()
    sessions = await service.list_sessions(user_id)
    return JSONResponse({"sessions": sessions, "total": len(sessions)})


@app.delete("/sessions/{session_id}")
async def delete_session(session_id: str, user_id: str):
    """Delete session and cascade-delete related content (memories/objects/cursors, AgentStore extension)"""
    service = await get_service()
    result = await service.delete_session(user_id=user_id, session_id=session_id)
    return JSONResponse(result)


@app.post("/artifacts")
async def save_artifact(req: SaveArtifactRequest):
    """Save artifact (AgentStore extension; text content or binary content_base64)"""
    service = await get_service()
    if req.content_base64:
        import base64

        try:
            content = base64.b64decode(req.content_base64)
        except Exception:
            raise HTTPException(status_code=400, detail="content_base64 decode failed (invalid base64)")
    elif req.content is not None:
        content = req.content
    else:
        raise HTTPException(status_code=400, detail="content or content_base64 must be provided")
    artifact = await service.save_artifact(
        content=content,
        type=req.type,
        session_id=req.session_id,
        user_id=req.user_id,
        description=req.description,
        filename=req.filename,
        tags=req.tags,
    )
    return JSONResponse(artifact.model_dump())


@app.get("/artifacts/{artifact_id}")
async def get_artifact(artifact_id: str):
    """Get artifact by ID (AgentStore extension, resolves _index pointer)"""
    service = await get_service()
    artifact = await service.get_artifact(artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    return JSONResponse(artifact)


@app.patch("/artifacts/{artifact_id}")
async def update_artifact(artifact_id: str, req: UpdateArtifactRequest):
    """Update artifact metadata (AgentStore extension; content stays immutable)"""
    service = await get_service()
    updates = req.model_dump(exclude_unset=True)
    artifact = await service.update_artifact(artifact_id, updates)
    if artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    return JSONResponse(artifact)


@app.get("/artifacts")
async def list_artifacts(
    user_id: str,
    session_id: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, ge=1),
):
    """List artifact metadata (AgentStore extension; --size enables pagination)"""
    service = await get_service()
    if page_size is not None:
        result = await service.list_artifacts_page(
            user_id=user_id, session_id=session_id, page=page, page_size=page_size
        )
        return JSONResponse(result)
    items = await service.list_artifacts(user_id=user_id, session_id=session_id)
    return JSONResponse({"artifacts": items, "total": len(items)})


@app.post("/artifacts/upload")
async def upload_artifact(
    file: UploadFile = File(...),
    session_id: str = Form(...),
    user_id: str = Form("default"),
    type: str | None = Form(None),
    description: str | None = Form(None),
    tags: str | None = Form(None),
):
    """Multipart artifact upload (raw bytes streamed directly to S3, no base64, won't fill memory)

    UploadFile → storage.store(fileobj) → boto3 upload_fileobj (chunked streaming).
    """
    if not type:
        type = file.filename.rsplit(".", 1)[-1] if "." in (file.filename or "") else "bin"
    service = await get_service()
    artifact = await service.save_artifact(
        content=file.file,
        type=type,
        session_id=session_id,
        user_id=user_id,
        description=description,
        filename=file.filename,
        tags=[t.strip() for t in tags.split(",") if t.strip()] if tags else [],
    )
    return JSONResponse(artifact.model_dump())


@app.get("/artifacts/{artifact_id}/content")
async def get_artifact_content(artifact_id: str):
    """Get raw artifact bytes (sets Content-Type by file extension)"""
    service = await get_service()
    meta = await service.get_artifact(artifact_id)
    if meta is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    storage_key = meta.get("storage_key", "")
    ext = storage_key.rsplit(".", 1)[-1] if "." in storage_key else ""
    mime = mime_type(ext)

    async with service._storage.open(storage_key, "rb") as f:
        content = f.read()
    return Response(content=content, media_type=mime)


@app.delete("/artifacts/{artifact_id}")
async def delete_artifact(artifact_id: str):
    """Delete artifact and its _index pointer (explicit cleanup, not cascaded by delete_session)"""
    service = await get_service()
    try:
        await service.delete_artifact(artifact_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    return JSONResponse({"artifact_id": artifact_id, "deleted": True})


# ==============================================================================
# Knowledge document endpoints (p5, RAG memory)
# ==============================================================================


@app.post("/knowledge/docs")
async def import_knowledge_doc(req: ImportKnowledgeRequest):
    """Import knowledge document: source doc stored under knowledge/ prefix + chunks into unified vector store

    Default verbatim chunking (infer=False, zero LLM dependency); dry_run previews the plan only.
    Idempotent: deduplication by source + chunk hash, safe to re-run or update docs.
    """
    service = await get_service()
    if req.content_base64:
        import base64

        try:
            data: str | bytes = base64.b64decode(req.content_base64)
        except Exception:
            raise HTTPException(status_code=400, detail="content_base64 decode failed (invalid base64)")
    elif req.content is not None:
        data = req.content
    else:
        raise HTTPException(status_code=400, detail="content or content_base64 must be provided")
    try:
        result = await service.import_knowledge_doc(
            source=req.source,
            data=data,
            user_id=req.user_id,
            infer=req.infer,
            tags=req.tags,
            dry_run=req.dry_run,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        # Migration gate rejects write (lock/tombstone) → 409 + readable reason
        raise HTTPException(status_code=409, detail=str(e))
    return JSONResponse(result)


@app.get("/knowledge/docs/content")
async def get_knowledge_doc_content(source: str, user_id: str = "default"):
    """Look up knowledge document source text by source name (refs traceability loop; PDF returns extracted text)"""
    service = await get_service()
    result = await service.get_knowledge_doc_content(user_id=user_id, source=source)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Knowledge doc {source} not found")
    return JSONResponse(result)


@app.get("/knowledge/docs")
async def list_knowledge_docs(user_id: str):
    """List imported knowledge docs (knowledge/ prefix manifest listing)"""
    service = await get_service()
    docs = await service.list_knowledge_docs(user_id=user_id)
    return JSONResponse({"docs": docs, "total": len(docs)})


# ==============================================================================
# Backup endpoints (p3-s6) — /backups resource CR
# ==============================================================================


@app.post("/backups")
async def create_backup():
    """Trigger one round of backup polling (CLI agentstore backup calls this endpoint)"""
    if not _sync_service:
        raise HTTPException(status_code=503, detail="Backup service not started")
    stats = await _sync_service.poll_once()
    if _usage_service and _usage_service.s3_exceeded():
        stats["s3_budget_exceeded"] = True
    return JSONResponse(stats)


@app.get("/backups")
async def list_backups():
    """List backed-up session entries in S3"""
    if not _sync_service:
        raise HTTPException(status_code=503, detail="Backup service not started")
    sessions = await _sync_service.list_synced_sessions()
    return JSONResponse({"sessions": sessions, "total": len(sessions)})


@app.get("/backups/{session_id}")
async def get_backup(session_id: str):
    """Download session export.json (isomorphic with opencode export, can be directly opencode import)"""
    if not _sync_service:
        raise HTTPException(status_code=503, detail="Backup service not started")
    data = await _sync_service.read_session_export(session_id)
    if data is None:
        raise HTTPException(status_code=404, detail=f"Backup for session {session_id} does not exist")
    return JSONResponse(data)


@app.post("/sessions/restore")
async def restore_session(request: Request):
    """Restore session from backup to local agent

    Request body: {"session_id": "ses_xxx", "workdir": "/path/to/project"}
    Or batch:    {"all": true, "workdir": "/path/to/project"}
    """
    body = await request.json()
    session_id = body.get("session_id")
    all_sessions = body.get("all", False)
    workdir = body.get("workdir", ".")

    if not _sync_service:
        raise HTTPException(status_code=503, detail="Backup service not started")

    from agentstore.sync_service import resolve_agent_cli

    # No blanket CLI gate: codex restores are pure file placement and need no CLI.
    # The opencode/zl export-import path checks for a CLI at the point of use instead.
    agent_cli = resolve_agent_cli(None)

    cwd_real = str(__import__("pathlib").Path(workdir).resolve())
    local_project_id = _sync_service.resolve_project_id(cwd_real)

    if all_sessions:
        cursor_entries = await _sync_service.list_synced_sessions()
        imported, skipped_local, skipped_other, no_backup, no_cli = 0, 0, 0, 0, 0
        for entry in cursor_entries:
            sid = entry.get("session_id")
            if not sid:
                continue
            sid_pid = entry.get("project_id")
            if sid_pid and local_project_id and sid_pid == local_project_id:
                pass
            elif sid_pid is None:
                src_dir = entry.get("directory", "")
                if not src_dir or str(__import__("pathlib").Path(src_dir).resolve()) != cwd_real:
                    skipped_other += 1
                    continue
            else:
                skipped_other += 1
                continue

            backup_msg_count = entry.get("messages", 0)
            src_agent = entry.get("source_agent")
            if src_agent == "codex":
                # Codex: line-count protection against the rollout file itself (no CLI export)
                local_lines = _local_rollout_lines(sid)
                if local_lines is not None and local_lines >= (entry.get("lines") or 0):
                    skipped_local += 1
                    continue
            elif agent_cli is None:
                no_cli += 1  # opencode/zl import needs a local CLI; codex rollout placement does not
                continue
            elif _local_has_more(src_agent, session_id=sid, backup_count=backup_msg_count):
                skipped_local += 1
                continue

            data = await _sync_service.read_session_export(sid)
            if data is None:
                rollout = await _sync_service.read_session_rollout(sid)
                if rollout is not None:
                    r = _restore_codex_rollout(rollout, sid, cwd_real)
                    if r.get("status") == "restored":
                        imported += 1
                    elif r.get("status") == "skipped":
                        skipped_local += 1
                    continue
                no_backup += 1
                continue
            _remap_directory(data, cwd_real)
            _agent_import(data, cwd_real)
            imported += 1

        return JSONResponse(
            {
                "imported": imported,
                "skipped_local_newer": skipped_local,
                "skipped_other_project": skipped_other,
                "no_backup": no_backup,
                "no_cli": no_cli,
            }
        )

    if not session_id:
        raise HTTPException(status_code=400, detail="session_id or all=true must be provided")

    data = await _sync_service.read_session_export(session_id)
    if data is None:
        # Codex rollout backup (filesystem sync target): file-placement restore
        rollout = await _sync_service.read_session_rollout(session_id)
        if rollout is None:
            raise HTTPException(
                status_code=404, detail=f"Backup for session {session_id} does not exist, cannot restore"
            )
        result = _restore_codex_rollout(rollout, session_id, cwd_real)
        return JSONResponse(result)

    src_agent = (data.get("info") or {}).get("source_agent")
    if not resolve_agent_cli(src_agent):
        raise HTTPException(status_code=503, detail="No agent CLI (opencode/zl) available in PATH")
    backup_msg_count = len(data.get("messages", []))
    if _local_has_more(src_agent, session_id, backup_msg_count):
        return JSONResponse(
            {"status": "skipped", "reason": "Local message count exceeds backup, skipping to protect newer data"}
        )

    _remap_directory(data, cwd_real)
    _agent_import(data, cwd_real)
    return JSONResponse(
        {"status": "restored", "session_id": session_id, "messages": backup_msg_count, "source_agent": src_agent}
    )


def _restore_codex_rollout(data: bytes, sid: str, workdir: str) -> dict:
    """Codex file-placement restore: remap cwd, write rollout into ~/.codex/sessions shard.

    Resume is directory-scan based (POC'd): a placed rollout becomes resumable.
    Local protection: skip when a local rollout with the same sid has >= lines.
    """
    from pathlib import Path

    from agentstore.rollout import remap_rollout_cwd, rollout_line_count, rollout_target_path, rollout_to_export

    remapped = remap_rollout_cwd(data, workdir)
    backup_lines = rollout_line_count(remapped)
    local_lines = _local_rollout_lines(sid)
    if local_lines is not None and local_lines >= backup_lines:
        return {"status": "skipped", "reason": "Local rollout has more/equal lines, protected from overwrite"}

    codex_home = Path.home() / ".codex"
    target = rollout_target_path(str(codex_home), sid, remapped)
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    Path(target).write_bytes(remapped)
    export = rollout_to_export(remapped)
    return {
        "status": "restored",
        "session_id": sid,
        "messages": len((export or {}).get("messages", [])),
        "source_agent": "codex",
        "path": target,
    }


def _local_rollout_lines(sid: str) -> int | None:
    """Line count of an existing local rollout for sid (max over all shards), None when absent"""
    from pathlib import Path

    from agentstore.rollout import rollout_line_count

    root = Path.home() / ".codex" / "sessions"
    if not root.is_dir():
        return None
    best: int | None = None
    for p in root.rglob(f"*{sid}.jsonl"):
        try:
            n = rollout_line_count(p.read_bytes())
        except Exception:
            continue
        best = n if best is None else max(best, n)
    return best


def _local_has_more(source_agent: str | None, session_id: str, backup_count: int) -> bool:
    import subprocess as sp

    from agentstore.sync_service import resolve_agent_cli

    cli = resolve_agent_cli(source_agent)
    if not cli:
        return True  # conservative: assume local data is newer when CLI unavailable
    try:
        result = sp.run([cli, "export", session_id], capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            return False
        data = __import__("json").loads(result.stdout)
        return len(data.get("messages", [])) > backup_count
    except Exception:
        return False


def _remap_directory(export_data: dict, target_dir: str):
    """Rewrite directory/path in export.json to local paths"""
    info = export_data.get("info", {})
    info["directory"] = target_dir
    for m in export_data.get("messages", []):
        mi = m.get("info", {})
        p = mi.get("path", {})
        if isinstance(p, dict):
            if "cwd" in p:
                p["cwd"] = target_dir
            if "root" in p:
                p["root"] = target_dir


def _agent_import(export_data: dict, workdir: str):
    import subprocess
    import tempfile

    from agentstore.sync_service import resolve_agent_cli

    src_agent = (export_data.get("info") or {}).get("source_agent")
    cli = resolve_agent_cli(src_agent)
    if not cli:
        raise HTTPException(status_code=503, detail="No agent CLI available for import")

    json_mod = __import__("json")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json_mod.dump(export_data, f, ensure_ascii=False)
        tmp = f.name
    try:
        subprocess.run([cli, "import", tmp], cwd=workdir, check=True, capture_output=True, text=True, timeout=60)
    finally:
        __import__("os").unlink(tmp)


# ==============================================================================
# Episode consolidation endpoints (p6)
# ==============================================================================


@app.post("/consolidate/trigger")
async def consolidate_trigger():
    """Async trigger one round of episode consolidation: returns immediately, server executes in background; progress can be queried via GET /consolidate/status running field"""
    if not _consolidation_service:
        raise HTTPException(status_code=503, detail="Episode consolidation service not started")
    return JSONResponse(await _consolidation_service.trigger())


@app.get("/consolidate/status")
async def consolidate_status():
    """Episode consolidation status (pending/consolidated/failed/next run estimate)"""
    if not _consolidation_service:
        raise HTTPException(status_code=503, detail="Episode consolidation service not started")
    return JSONResponse(await _consolidation_service.status())


@app.post("/consolidate/retry")
async def consolidate_retry(request: Request):
    """Reset permanently failed sessions so the idle loop picks them up again (immediate=true triggers one round asynchronously, returns triggered immediately)"""
    if not _consolidation_service:
        raise HTTPException(status_code=503, detail="Episode consolidation service not started")
    body = await request.json() if request.headers.get("content-length") else {}
    session_ids = body.get("session_ids") or None
    immediate = body.get("immediate", False)
    result = await _consolidation_service.retry_failed(session_ids=session_ids, immediate=immediate)
    return JSONResponse(result)


@app.post("/consolidate/gc")
async def consolidate_gc(request: Request):
    """Clean up state zombie entries (superseded rules / rule_id 404 / orphan task cards); dry_run=false to persist"""
    if not _consolidation_service:
        raise HTTPException(status_code=503, detail="Episode consolidation service not started")
    body = await request.json() if request.headers.get("content-length") else {}
    result = await _consolidation_service.gc(dry_run=body.get("dry_run", True))
    if _usage_service and _usage_service.s3_exceeded():
        result["s3_budget_exceeded"] = True
    return JSONResponse(result)


@app.get("/tasks/active")
async def active_tasks(scene: str | None = None):
    """In-progress task cards (p7-s2 checkpoint resume read interface)

    Pass scene=cwd to return only this project's tasks (plugin injection by cwd);
    omit to return all in-progress tasks.
    """
    service = await get_service()
    all_mem = await service.get_all_memories("default")
    tasks = []
    for m in all_mem.results:
        meta = m.metadata or {}
        if meta.get("type") != "task" or meta.get("status") != "in_progress":
            continue
        if scene and meta.get("scene") != scene:
            continue
        tasks.append(
            {
                "goal": meta.get("goal", ""),
                "current_step": meta.get("current_step", ""),
                "pending": meta.get("pending", []),
                "blocker": meta.get("blocker", ""),
                "session_id": meta.get("session_id", ""),
                "scene": meta.get("scene", ""),
                "occurred_at": meta.get("occurred_at", 0),
            }
        )
    return JSONResponse({"tasks": tasks, "count": len(tasks)})


# ==============================================================================
# Health check
# ==============================================================================


@app.get("/health")
async def health():
    """Health check"""
    return JSONResponse({"status": "ok", "service": "agentstore", "version": _APP_VERSION})


@app.get("/usage")
async def get_usage(days: int = 7):
    """Token usage & budget status (F14): today's prompt/completion/total by scope
    (episodes/rules/directives/tasks/tags/mem0_infer), budget limit + exceeded flag,
    and up to `days` days of history (UTC days, all devices summed)."""
    if _usage_service is None:
        return JSONResponse({"detail": "usage accounting not running"}, status_code=503)
    return JSONResponse(_usage_service.summary(days=max(1, min(days, 31))))


# ==============================================================================
# Startup
# ==============================================================================


def main():
    import uvicorn

    port = int(os.environ.get("AGENTSTORE_PORT", "8080"))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
