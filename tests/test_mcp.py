"""MCP Server integration tests

Tests AgentStore MCP Server tool registration and invocation.

MCP tool selection principles (why 10 tools, not mirroring full REST API):
1. Minimum complete surface: only expose interfaces agents call on-demand in conversation, no mirroring ops/audit endpoints
2. Dual-path complement: information already covered by push (plugin injection: memory count/rules/task cards) doesn't need pull tools
3. Symmetric closure: artifacts with save must have get+list (read loop), knowledge docs with import must have get original text
4. Search-preferred paths go through search_memory (list_sessions/episodes/knowledge content surface already covered)
"""

import importlib.metadata

import pytest

pytestmark = pytest.mark.integration

from mcp_server import server


class TestMCPServerDefinition:
    """MCP Server definition tests"""

    def test_server_name(self):
        assert server.name == "agentstore"

    def test_server_title(self):
        assert server.title == "AgentStore"

    def test_server_version(self):
        try:
            expected = importlib.metadata.version("agentstore")
        except importlib.metadata.PackageNotFoundError:
            expected = "dev"
        assert server.version == expected

    def test_server_description(self):
        assert "memory" in server.description.lower() or "Agent" in server.description


class TestMCPTools:
    """MCP tool registration tests"""

    @pytest.mark.asyncio
    async def test_tools_registered(self):
        """Verify all 10 tools are registered"""
        tools = await server.list_tools()
        tool_names = [t.name for t in tools]
        expected = [
            "add_memory",
            "search_memory",
            "get_memory",
            "delete_memory",
            "get_all_memories",
            "save_artifact",
            "get_session_history",
            "get_artifact",
            "list_artifacts",
            "get_knowledge_doc",
        ]
        for name in expected:
            assert name in tool_names, f"tool {name} not registered"

    @pytest.mark.asyncio
    async def test_tool_count(self):
        """Tool count = 10"""
        tools = await server.list_tools()
        assert len(tools) == 10

    @pytest.mark.asyncio
    async def test_tool_schemas(self):
        """Each tool has description and input_schema"""
        tools = await server.list_tools()
        for tool in tools:
            assert tool.description, f"tool {tool.name} missing description"
            assert tool.input_schema, f"tool {tool.name} missing input_schema"
            assert tool.input_schema.get("type") == "object"

    @pytest.mark.asyncio
    async def test_add_memory_schema(self):
        """add_memory tool input_schema contains required fields"""
        tools = await server.list_tools()
        add_tool = next(t for t in tools if t.name == "add_memory")
        schema = add_tool.input_schema
        assert "messages" in schema.get("properties", {})
        assert "user_id" in schema.get("properties", {})
        assert "user_id" in schema.get("required", [])

    @pytest.mark.asyncio
    async def test_get_artifact_schema(self):
        """get_artifact tool input_schema contains artifact_id"""
        tools = await server.list_tools()
        tool = next(t for t in tools if t.name == "get_artifact")
        schema = tool.input_schema
        assert "artifact_id" in schema.get("properties", {})
        assert "artifact_id" in schema.get("required", [])

    @pytest.mark.asyncio
    async def test_list_artifacts_schema(self):
        """list_artifacts tool input_schema contains user_id"""
        tools = await server.list_tools()
        tool = next(t for t in tools if t.name == "list_artifacts")
        schema = tool.input_schema
        assert "user_id" in schema.get("properties", {})
        assert "user_id" in schema.get("required", [])

    @pytest.mark.asyncio
    async def test_get_knowledge_doc_schema(self):
        """get_knowledge_doc tool input_schema contains source"""
        tools = await server.list_tools()
        tool = next(t for t in tools if t.name == "get_knowledge_doc")
        schema = tool.input_schema
        assert "source" in schema.get("properties", {})
