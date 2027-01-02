#!/usr/bin/env python3
"""AgentStore MCP Server

Uses MCP 2.x SDK's MCPServer (formerly FastMCP) to implement MCP Streamable HTTP Server.
Mounted to FastAPI's /mcp path via streamable_http_app(), sharing port 8080 with the REST API.

Usage:
    # Start together with REST API (recommended)
    python api_server.py

    # Or start MCP Server standalone
    python mcp_server.py
"""

import asyncio
import importlib.metadata
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.mcpserver import MCPServer

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService

logger = logging.getLogger(__name__)

# ==============================================================================
# Global MemoryService singleton
#
# Note: mcp_server.py no longer independently creates MemoryService;
# instead it reuses get_service() from api_server.py,
# avoiding lock conflicts from two instances accessing the same Qdrant local path.
# ==============================================================================

_service: MemoryService | None = None


async def get_service() -> MemoryService:
    """Reuse api_server's get_service (same MemoryService instance)"""
    global _service
    if _service is None:
        # Prefer reusing api_server's instance
        try:
            from api_server import get_service as api_get_service

            _service = await api_get_service()
            return _service
        except ImportError:
            pass

        # Only create a new instance when running standalone
        config = AgentStoreConfig(os.getenv("AGENTSTORE_CONFIG", "config.yaml"))
        _service = MemoryService(config)
        await _service.init()
    return _service


# ==============================================================================
# MCP Server definition
# ==============================================================================

try:
    _APP_VERSION = importlib.metadata.version("agentstore")
except importlib.metadata.PackageNotFoundError:  # dev tree without installed dist-info
    _APP_VERSION = "dev"

server = MCPServer(
    name="agentstore",
    title="AgentStore",
    description="AI Agent cloud memory storage — memory refinement, retrieval, session management, artifact hosting",
    version=_APP_VERSION,
)


@server.tool(
    description="Save conversation messages and refine memories to AgentStore. Messages are refined into structured memories by LLM and stored in the cloud."
)
async def add_memory(
    messages: list[dict],
    user_id: str,
    session_id: str = None,
    app_id: str = None,
    directory: str = None,
) -> str:
    """Save conversation messages, asynchronously refine memories.

    Project scope: pass `directory` (current working directory) so memories anchor to the
    project (git remote owner-repo); explicit `app_id` overrides. Without either, the
    session's stored directory is used when available.
    """
    service = await get_service()
    if not app_id and directory:
        from agentstore.project_id import resolve_app_id

        app_id = resolve_app_id(directory)
    if not app_id and session_id:
        app_id = await service.session_app_id(user_id, session_id)
    result = await service.add_messages(
        messages=messages,
        user_id=user_id,
        session_id=session_id,
        app_id=app_id,
        request_metadata={"source": "mcp", "directory": directory},
    )
    return f"Saved {result['memories_created']} memories to session {result['session_id']}"


@server.tool(
    description=(
        "Semantic search for long-term memories in AgentStore. Returns the most relevant "
        "memory list for the user query. Default is a global search across all projects: "
        "omit `directory`/`app_id` unless you deliberately want to narrow results to one "
        "project - the filter is exact and excludes unscoped memories such as imported "
        "knowledge."
    )
)
async def search_memory(query: str, user_id: str, top_k: int = 10, app_id: str = None, directory: str = None) -> str:
    """Semantic search memories.

    Default (recommended): omit `directory`/`app_id` for a global search across all
    projects and unscoped memories (relevance-ranked). Project scope: pass `directory`
    (current working directory) to hard-filter results to the current project (git
    remote owner-repo); explicit `app_id` overrides. The filter is exact - memories
    without a project scope (e.g. imported knowledge, older captures) are excluded
    when `directory`/`app_id` is passed.
    """
    service = await get_service()
    if not app_id and directory:
        from agentstore.project_id import resolve_app_id

        app_id = resolve_app_id(directory)
    filters = service.inject_app_id_filter(None, app_id) if app_id else None
    result = await service.search_memory(query=query, user_id=user_id, top_k=top_k, filters=filters)
    if not result.results:
        return "No related memories found."
    lines = []
    for item in result.results:
        score_str = f"{item.score:.4f}" if item.score is not None else "N/A"
        lines.append(f"- {item.memory} (relevance: {score_str})")
    return f"Found {result.total} related memories:\n" + "\n".join(lines)


@server.tool(description="Get single memory details from AgentStore by memory_id.")
async def get_memory(memory_id: str) -> str:
    """Get single memory"""
    service = await get_service()
    mem = await asyncio.to_thread(service._memory.get, memory_id)
    if mem is None:
        return f"Memory {memory_id} does not exist."
    return f"Memory content: {mem.get('memory', mem)}"


@server.tool(description="Delete a specific memory in AgentStore.")
async def delete_memory(memory_id: str) -> str:
    """Delete memory"""
    service = await get_service()
    await service.delete_memory(memory_id)
    return f"Memory {memory_id} deleted."


@server.tool(description="List all of the user's memories in AgentStore.")
async def get_all_memories(user_id: str) -> str:
    """List all memories"""
    service = await get_service()
    result = await service.get_all_memories(user_id=user_id)
    if not result.results:
        return f"User {user_id} has no memories."
    lines = [f"- [{m.id}] {m.memory}" for m in result.results]
    return f"User {user_id} has {result.total} memories:\n" + "\n".join(lines)


@server.tool(description="Save Agent-produced artifacts (code/docs/images etc.) to AgentStore object storage.")
async def save_artifact(
    content: str,
    type: str,
    session_id: str,
    user_id: str,
    description: str = None,
    filename: str = None,
    tags: list[str] = None,
) -> str:
    """Save artifact"""
    service = await get_service()
    artifact = await service.save_artifact(
        content=content,
        type=type,
        session_id=session_id,
        user_id=user_id,
        description=description,
        filename=filename,
        tags=tags,
    )
    return f"Artifact saved: {artifact.artifact_id} → {artifact.s3_path}"


@server.tool(description="Get the complete history of messages for a specified session.")
async def get_session_history(session_id: str, user_id: str) -> str:
    """Get session history"""
    service = await get_service()
    messages = await service.get_session_history(user_id, session_id)
    if not messages:
        return f"Session {session_id} does not exist or has no messages."
    lines = [f"[{m.get('role', '?')}] {m.get('content', '')[:100]}" for m in messages]
    return f"Session {session_id} has {len(messages)} messages:\n" + "\n".join(lines)


@server.tool(
    description=(
        "Get Agent-produced artifact content by artifact_id. Text artifacts return original; "
        "binary artifacts return base64-encoded content (for download and restore); "
        "large files return metadata only."
    )
)
async def get_artifact(artifact_id: str) -> str:
    """Get artifact"""
    service = await get_service()
    artifact = await service.get_artifact(artifact_id)
    if artifact is None:
        return f"Artifact {artifact_id} does not exist."
    content = artifact.get("content", "")
    if content:
        return f"Artifact {artifact_id} ({artifact.get('type', '?')}, {artifact.get('size_bytes', 0)}B):\n{content}"
    if artifact.get("content_base64"):
        return (
            f"Artifact {artifact_id} ({artifact.get('type', '?')}, binary {artifact.get('size_bytes', 0)}B):\n"
            f"[base64] {artifact['content_base64'][:200]}... (truncated, full content {len(artifact['content_base64'])} chars)"
            if len(artifact["content_base64"]) > 200
            else f"[base64] {artifact['content_base64']}"
        )
    return (
        f"Artifact {artifact_id} ({artifact.get('type', '?')}, {artifact.get('size_bytes', 0)}B)"
        f"\nPath: {artifact.get('s3_path', '?')}"
    )


@server.tool(
    description="List all artifacts saved by the user in AgentStore. Can filter by session_id, returns artifact ID, type, and path list."
)
async def list_artifacts(user_id: str, session_id: str = None) -> str:
    """List artifacts"""
    service = await get_service()
    artifacts = await service.list_artifacts(user_id=user_id, session_id=session_id)
    if not artifacts:
        scope = f"Session {session_id}" if session_id else f"User {user_id}"
        return f"{scope} has no artifacts."
    scope = f"Session {session_id}" if session_id else f"User {user_id}"
    lines = [f"- {a['artifact_id']}.{a['type']} ({a.get('filename') or '-'}; {a.get('s3_key', '')})" for a in artifacts]
    return f"{scope} has {len(artifacts)} artifacts:\n" + "\n".join(lines)


@server.tool(
    description=(
        "Get the original text of a knowledge document imported into the knowledge base by source name. "
        "Supports md/txt/pdf (PDF auto-extracts text). "
        "Agent can use this for source tracing, citation, or document-based decisions."
    )
)
async def get_knowledge_doc(source: str, user_id: str = "default") -> str:
    """Get knowledge document original text"""
    service = await get_service()
    doc = await service.get_knowledge_doc_content(user_id=user_id, source=source)
    if doc is None:
        return f"Knowledge document {source} does not exist."
    content = doc.get("content", "")
    extra = ""
    if doc.get("truncated"):
        extra = "\n(Content truncated to 200K chars. Get full original via REST API /artifacts/{id}/content)"
    tags_str = f", tags: {', '.join(doc.get('tags', []))}" if doc.get("tags") else ""
    return f"Knowledge document: {source} ({doc.get('encoding', 'text')}{tags_str}):\n{content}{extra}"


# ==============================================================================
# Mount to FastAPI / standalone launch
# ==============================================================================


def get_mcp_app():
    """Get MCP Streamable HTTP Starlette app (for mounting to FastAPI)

    Note: when mounted to FastAPI's /mcp, FastAPI strips the /mcp prefix,
    so MCP's internal streamable_http_path should be set to "/", making the final path /mcp/.
    """
    return server.streamable_http_app(streamable_http_path="/")


def main():
    """Standalone MCP Server launch"""
    import uvicorn

    app = get_mcp_app()
    uvicorn.run(app, host="127.0.0.1", port=8081, log_level="info")


if __name__ == "__main__":
    main()
