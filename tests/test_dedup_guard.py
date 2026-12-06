"""Echo pollution guardrail (F3 reflection #11): infer path extraction prompt must carry
"existing memories are for dedup only" instructions

Background: mem0 extraction prompt feeds semantically nearby existing memories
(Existing Memories section) to the LLM, which often restates them as new facts
(measured 26% noise in knowledge import). The guardrail instruction is injected
via mem0 add's prompt parameter; the verbatim (infer=False) path is unaffected.
"""

import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import _DEDUP_GUARD_PROMPT, MemoryService
from agentstore.storage.factory import get_file_storage

_CONFIG = """
storage:
  backend: local
  path: /tmp/agentstore-test-dedup-guard
vector_store:
  provider: qdrant
  qdrant:
    path: /tmp/agentstore-test-dedup-guard-qdrant
    collection_name: t
    embedding_model_dims: 1024
llm:
  provider: openai
  config:
    model: dummy
    openai_base_url: http://127.0.0.1:9
    api_key: dummy
embedder:
  provider: fastembed
  config:
    model: intfloat/multilingual-e5-large
"""


class _SpyMemory:
    """Captures add() / delete() call parameters (no real mem0/LLM invocation)"""

    def __init__(self):
        self.calls: list[dict] = []
        self.deleted: list[str] = []
        self._next_id = 0

    def add(self, **kwargs):
        self._next_id += 1
        self.calls.append(kwargs)
        return {
            "results": [
                {
                    "id": f"m{self._next_id}",
                    "memory": "extracted: " + str(kwargs.get("messages", [{}])[0].get("content", ""))[:60],
                }
            ]
        }

    def delete(self, memory_id):
        self.deleted.append(memory_id)

    def get_all(self, **_kw):
        return {"results": []}


def _svc(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_CONFIG)
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    spy = _SpyMemory()
    monkeypatch.setattr(svc, "_memory", spy)
    monkeypatch.setattr(svc, "_storage", get_file_storage(backend="local", storage_path=str(tmp_path / "store")))
    return svc, spy


@pytest.mark.asyncio
async def test_add_messages_infer_carries_guard(tmp_path, monkeypatch):
    """Conversation extraction path: infer=True carries guardrail; with timestamp, guardrail coexists with date anchor"""
    svc, spy = _svc(tmp_path, monkeypatch)
    await svc.add_messages(messages=[{"role": "user", "content": "测试护栏"}], user_id="u", session_id="s1")
    prompt = spy.calls[0].get("prompt") or ""
    assert "DEDUPLICATION CONTEXT RULE" in prompt
    assert "Existing Memories" in prompt

    await svc.add_messages(
        messages=[{"role": "user", "content": "测试护栏+日期"}], user_id="u", session_id="s2", timestamp=1793496225
    )
    prompt2 = spy.calls[1].get("prompt") or ""
    assert "DEDUPLICATION CONTEXT RULE" in prompt2
    assert "TEMPORAL GROUNDING OVERRIDE" in prompt2


@pytest.mark.asyncio
async def test_add_messages_verbatim_no_guard(tmp_path, monkeypatch):
    """Verbatim (infer=False) does not go through LLM, must not attach prompt"""
    svc, spy = _svc(tmp_path, monkeypatch)
    await svc.add_messages(
        messages=[{"role": "user", "content": "原样存储"}], user_id="u", session_id="s3", infer=False
    )
    assert "prompt" not in spy.calls[0]


@pytest.mark.asyncio
async def test_knowledge_import_infer_carries_guard(tmp_path, monkeypatch):
    """Knowledge import infer mode: every chunk extraction carries guardrail (primary echo pollution path)"""
    svc, spy = _svc(tmp_path, monkeypatch)
    md = "# Topic\n\n" + ("运维手册内容段落。" * 50)
    await svc.import_knowledge_doc(source="guard-test.md", data=md, user_id="u", infer=True)
    assert spy.calls, "infer mode should invoke add"
    for call in spy.calls:
        assert "DEDUPLICATION CONTEXT RULE" in (call.get("prompt") or "")


@pytest.mark.asyncio
async def test_knowledge_import_verbatim_no_guard(tmp_path, monkeypatch):
    """Knowledge import verbatim mode: no prompt attached (zero LLM calls)"""
    svc, spy = _svc(tmp_path, monkeypatch)
    md = "# Topic\n\n" + ("运维手册内容段落。" * 50)
    await svc.import_knowledge_doc(source="guard-verbatim.md", data=md, user_id="u", infer=False)
    for call in spy.calls:
        assert "prompt" not in call


def test_guard_prompt_text_selfcheck():
    """Guardrail text self-check: covers three key constraints (dedup only / never restate / only from new messages)"""
    assert "NEVER copy, restate" in _DEDUP_GUARD_PROMPT
    assert "STRICTLY from the new messages" in _DEDUP_GUARD_PROMPT
    assert "empty memory list" in _DEDUP_GUARD_PROMPT


class TestKnowledgeInferUpgrade:
    """Retroactive infer upgrade: verbatim→infer re-processing + idempotent rerun guard"""

    def _md(self) -> str:
        return "# Test\n\n" + ("段落内容。" * 50)

    @pytest.mark.asyncio
    async def test_verbatim_to_infer_upgrade(self, tmp_path, monkeypatch):
        """First import verbatim, then re-import with --infer: old memories deleted, all chunks re-processed through LLM"""
        svc, spy = _svc(tmp_path, monkeypatch)
        md = self._md()
        # Step 1: verbatim import
        r1 = await svc.import_knowledge_doc(source="up.md", data=md, user_id="u", infer=False)
        verbatim_count = r1["chunks_new"]
        assert verbatim_count == r1["chunks_total"] > 0
        spy.calls.clear()

        # Step 2: re-import with infer (triggers upgrade)
        r2 = await svc.import_knowledge_doc(source="up.md", data=md, user_id="u", infer=True)
        assert r2["memories_created"] == verbatim_count
        # Old memories deleted
        assert len(spy.deleted) == verbatim_count
        # New memories created with infer=True
        assert len(spy.calls) == verbatim_count
        for call in spy.calls:
            assert call["infer"] is True
            assert "DEDUPLICATION CONTEXT RULE" in (call.get("prompt") or "")

        # Step 3: re-import with infer again (idempotent - manifest already has infer_applied=True)
        spy.calls.clear()
        spy.deleted.clear()
        r3 = await svc.import_knowledge_doc(source="up.md", data=md, user_id="u", infer=True)
        assert r3["chunks_new"] == 0
        assert r3["chunks_skipped"] == r3["chunks_total"]
        assert r3["memories_created"] == 0
        assert len(spy.deleted) == 0  # No deletions on idempotent rerun
        assert len(spy.calls) == 0

    @pytest.mark.asyncio
    async def test_verbatim_dry_run_reports_upgrade(self, tmp_path, monkeypatch):
        """dry_run with infer on a verbatim-imported doc reports infer_upgrade flag and full re-process plan"""
        svc, spy = _svc(tmp_path, monkeypatch)
        md = self._md()
        # Import verbatim first
        r1 = await svc.import_knowledge_doc(source="dry-up.md", data=md, user_id="u", infer=False)
        total = r1["chunks_total"]
        spy.calls.clear()

        # dry_run with infer
        plan = await svc.import_knowledge_doc(source="dry-up.md", data=md, user_id="u", infer=True, dry_run=True)
        assert plan["dry_run"] is True
        assert plan["infer_upgrade"] is True
        assert plan["chunks_new"] == total
        assert plan["chunks_skipped"] == 0
        assert len(spy.calls) == 0  # dry_run writes nothing
        assert len(spy.deleted) == 0

    @pytest.mark.asyncio
    async def test_infer_first_then_idempotent(self, tmp_path, monkeypatch):
        """First import with infer writes infer_applied=True; re-import skips all chunks"""
        svc, spy = _svc(tmp_path, monkeypatch)
        md = self._md()
        r1 = await svc.import_knowledge_doc(source="inf.md", data=md, user_id="u", infer=True)
        assert r1["memories_created"] == r1["chunks_new"] > 0
        spy.calls.clear()
        spy.deleted.clear()

        r2 = await svc.import_knowledge_doc(source="inf.md", data=md, user_id="u", infer=True)
        assert r2["chunks_new"] == 0
        assert r2["chunks_skipped"] == r2["chunks_total"]
        assert r2["memories_created"] == 0
        assert len(spy.deleted) == 0
        assert len(spy.calls) == 0
