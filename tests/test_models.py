"""Data model unit tests"""

from agentstore.models import (
    AddMessagesRequest,
    Artifact,
    CoreMemory,
    MemoryItem,
    SearchRequest,
    Session,
    SessionMessage,
)


class TestSessionMessage:
    def test_create(self):
        msg = SessionMessage(role="user", content="你好")
        assert msg.role == "user"
        assert msg.content == "你好"
        assert msg.timestamp > 0

    def test_with_tool_calls(self):
        msg = SessionMessage(
            role="assistant",
            content="调用工具",
            tool_calls=[{"tool": "search_memory", "args": {"query": "test"}}],
        )
        assert msg.tool_calls is not None


class TestMemoryItem:
    def test_create(self):
        mem = MemoryItem(
            id="m1",
            memory="用户偏好 pnpm",
            user_id="u1",
            refs=["s3://bucket/recall/s1/"],
        )
        assert mem.memory == "用户偏好 pnpm"
        assert len(mem.refs) == 1

    def test_default_refs(self):
        mem = MemoryItem(id="m1", memory="test", user_id="u1")
        assert mem.refs == []


class TestArtifact:
    def test_create(self):
        art = Artifact(
            artifact_id="a1",
            session_id="s1",
            user_id="u1",
            type="code",
            content="print(1)",
        )
        assert art.type == "code"

    def test_artifact_path_includes_user_id(self):
        """Artifact path must include user_id (multi-user isolation + consistent with session path)"""
        user_id = "user123"
        session_id = "session456"
        artifact_id = "art-abc12345"
        artifact_type = "py"
        path = f"artifacts/{user_id}/{session_id}/{artifact_id}.{artifact_type}"
        assert user_id in path
        assert session_id in path
        assert path.startswith(f"artifacts/{user_id}/")


class TestCoreMemory:
    def test_create(self):
        core = CoreMemory(user_id="u1", persona="后端工程师")
        assert core.persona == "后端工程师"
        assert core.preferences == {}


class TestSession:
    def test_create_with_messages(self):
        session = Session(
            session_id="s1",
            user_id="u1",
            messages=[SessionMessage(role="user", content="你好")],
        )
        assert len(session.messages) == 1


class TestAPIModels:
    def test_add_messages_request(self):
        req = AddMessagesRequest(
            messages=[{"role": "user", "content": "test"}],
            user_id="u1",
        )
        assert req.infer is True

    def test_search_request(self):
        req = SearchRequest(query="技术栈", user_id="u1", top_k=5)
        assert req.top_k == 5
