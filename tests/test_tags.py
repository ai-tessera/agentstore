"""Tag system tests (type default / _suggest_tags batch tagging / manual tag union / knowledge infer tagging)

Discipline: all fake/spy, no real LLM/network/S3; one behavior point per test.
"""

import json

import pytest

from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.storage.factory import get_file_storage

_CONFIG = """
storage:
  backend: local
  path: /tmp/agentstore-test-tags
vector_store:
  provider: qdrant
  qdrant:
    path: /tmp/agentstore-test-tags-qdrant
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


class _SpyLlm:
    def __init__(self, payload: dict | Exception):
        self._payload = payload
        self.calls = []

    def generate_response(self, messages=None, response_format=None):
        self.calls.append(messages)
        if isinstance(self._payload, Exception):
            raise self._payload
        return json.dumps(self._payload, ensure_ascii=False)


class _SpyMemory:
    """Spy capturing add/update calls (with LLM stub)"""

    def __init__(self, llm_payload: dict | Exception = None):
        self.add_calls: list[dict] = []
        self.update_calls: list[tuple] = []
        self.llm = _SpyLlm(llm_payload if llm_payload is not None else {"tags": [["测试标签"]]})

    def add(self, **kwargs):
        self.add_calls.append(kwargs)
        return {"results": [{"id": f"m{len(self.add_calls)}", "memory": kwargs["messages"][0]["content"][:50]}]}

    def update(self, memory_id, text=None, metadata=None):
        self.update_calls.append((memory_id, text, metadata))

    def get_all(self, **_kw):
        return {"results": []}


def _svc(tmp_path, monkeypatch, llm_payload=None):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(_CONFIG)
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    spy = _SpyMemory(llm_payload)
    monkeypatch.setattr(svc, "_memory", spy)
    monkeypatch.setattr(svc, "_storage", get_file_storage(backend="local", storage_path=str(tmp_path / "store")))
    return svc, spy


@pytest.mark.asyncio
async def test_conversation_default_type_memory(tmp_path, monkeypatch):
    """Conversation path metadata.type defaults to 'memory' (eliminates untagged norm)"""
    svc, spy = _svc(tmp_path, monkeypatch)
    await svc.add_messages([{"role": "user", "content": "测试默认类型"}], user_id="u", session_id="s1", infer=False)
    assert spy.add_calls[0]["metadata"]["type"] == "memory"


@pytest.mark.asyncio
async def test_manual_tags_written_and_truncated(tmp_path, monkeypatch):
    """Manual tags written to metadata, truncated to 12 chars"""
    svc, spy = _svc(tmp_path, monkeypatch)
    await svc.add_messages(
        [{"role": "user", "content": "x"}], user_id="u", session_id="s2", infer=False, tags=["网络代理", "超长标签" * 5]
    )
    assert spy.add_calls[0]["metadata"]["tags"] == ["网络代理", "超长标签" * 3]  # 20-char truncated to 12 chars


@pytest.mark.asyncio
async def test_auto_tagging_infer_merges_with_manual(tmp_path, monkeypatch):
    """infer path auto-tags and merges with manual tags via union dedup (manual takes priority)"""
    svc, spy = _svc(tmp_path, monkeypatch, llm_payload={"tags": [["自动标签A", "手动标签"]]})
    await svc.add_messages(
        [{"role": "user", "content": "需要提炼的内容"}], user_id="u", session_id="s3", infer=True, tags=["手动标签"]
    )
    assert spy.llm.calls, "infer path should trigger tagging LLM call"
    _id, _text, meta = spy.update_calls[0]
    assert sorted(meta["tags"]) == ["手动标签", "自动标签A"]


@pytest.mark.asyncio
async def test_auto_tagging_llm_failure_degrades_silently(tmp_path, monkeypatch):
    """Tagging LLM failure → no tags, no error (degradation path)"""
    svc, spy = _svc(tmp_path, monkeypatch, llm_payload=RuntimeError("LLM down"))
    result = await svc.add_messages([{"role": "user", "content": "提炼内容"}], user_id="u", session_id="s4", infer=True)
    assert result["memories_created"] == 1  # extraction itself unaffected
    assert spy.update_calls == []  # no tags written


@pytest.mark.asyncio
async def test_suggest_tags_malformed_llm_output(tmp_path, monkeypatch):
    """LLM returns malformed output (mismatched lengths / non-list) → empty tags per item"""
    svc, spy = _svc(tmp_path, monkeypatch, llm_payload={"tags": [["只有一条"]]})
    out = await svc._suggest_tags(["文本一", "文本二"])
    assert out == [[], []]


@pytest.mark.asyncio
async def test_suggest_tags_empty_input_no_llm(tmp_path, monkeypatch):
    """Empty input should not trigger LLM call"""
    svc, spy = _svc(tmp_path, monkeypatch)
    out = await svc._suggest_tags([])
    assert out == []
    assert spy.llm.calls == []


@pytest.mark.asyncio
async def test_knowledge_infer_auto_tagging(tmp_path, monkeypatch):
    """Knowledge import infer path: full document batch tagging, union with --tags (manual takes priority)"""
    svc, spy = _svc(tmp_path, monkeypatch, llm_payload={"tags": [["运维", "巡检"]]})
    md = "# 巡检手册\n\n" + ("磁盘巡检每日执行，温度阈值 45 度。" * 30)
    await svc.import_knowledge_doc(source="raid.md", data=md, user_id="u", infer=True, tags=["文档标签"])
    assert spy.llm.calls, "knowledge infer should batch tag"
    _id, _text, meta = spy.update_calls[0]
    assert set(meta["tags"]) >= {"文档标签"}


@pytest.mark.asyncio
async def test_knowledge_verbatim_no_auto_tagging(tmp_path, monkeypatch):
    """Knowledge verbatim path: no tagging LLM call triggered"""
    svc, spy = _svc(tmp_path, monkeypatch)
    md = "# 巡检手册\n\n" + ("磁盘巡检每日执行，温度阈值 45 度。" * 30)
    await svc.import_knowledge_doc(source="raid-v.md", data=md, user_id="u", infer=False)
    assert spy.llm.calls == []
