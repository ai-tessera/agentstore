"""Typed-placeholder redaction (config-gated writes and LLM egress masking)

Covers: each of the 8 rule classes (positive), false-positive corpus
(UUID / git hash / SHA-256 / ports / epoch timestamps / plain text),
idempotence, rule-ordering shield (PEM body not double-counted by
HIGH_ENTROPY), write-path copies (raw evidence stays verbatim), and all LLM
egress integrations (consolidation, mem0, tagging; enabled masks, disabled
verbatim).
"""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentstore.consolidation_service import ConsolidationService
from agentstore.llm_client import AgentStoreConfig
from agentstore.memory_service import MemoryService
from agentstore.redaction import redact, redact_messages, redaction_enabled
from agentstore.storage.factory import get_file_storage
from agentstore.usage import instrument_mem0_llm

_SECRET = "key sk-proj-abc123def456ghi789 mail admin@example.com"


def _spy_memory():
    class Spy:
        def __init__(self):
            self.calls = []
            self.updates = []
            self._n = 0

        def add(self, **kwargs):
            self._n += 1
            self.calls.append(kwargs)
            text = str(kwargs.get("messages", [{}])[0].get("content", ""))
            return {"results": [{"id": f"m{self._n}", "memory": text[:80]}]}

        def update(self, **kwargs):
            self.updates.append(kwargs)
            return {"status": "ok"}

        def delete(self, memory_id):
            pass

        def get_all(self, **_kw):
            return {"results": []}

    return Spy()


_CONFIG_TEMPLATE = """
identity:
  user_id: default
storage:
  backend: local
  path: {storage}
vector_store:
  provider: qdrant
  qdrant:
    path: {qdrant}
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
{redaction}
"""


def _memory_svc(tmp_path, monkeypatch, redaction_yaml="redaction:\n  enabled: true"):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        _CONFIG_TEMPLATE.format(
            storage=tmp_path / "store",
            qdrant=tmp_path / "qdrant",
            redaction=redaction_yaml,
        )
    )
    svc = MemoryService(AgentStoreConfig(str(cfg_path)))
    svc._device_id = "testdev"
    spy = _spy_memory()
    storage = get_file_storage(backend="local", storage_path=str(tmp_path / "store"))
    monkeypatch.setattr(svc, "_memory", spy)
    monkeypatch.setattr(svc, "_storage", storage)
    return svc, spy, storage


class TestPositiveClasses:
    def test_private_key_block(self):
        pem = (
            "-----BEGIN RSA PRIVATE KEY-----\n"  # gitleaks:allow -- synthetic fixture
            "MIIBOg09AAbCa1Of\nbGlBa64edPU=\n"
            "-----END RSA PRIVATE KEY-----"
        )
        text, n = redact(f"config contains:\n{pem}\nend")
        assert n == 1
        assert "[PRIVATE_KEY]" in text
        assert "MIIBOg09AAbCa1Of" not in text

    def test_url_credential(self):
        text, n = redact("connect mysql://admin:secret@db.host:3306/db now")
        assert n == 1
        assert "mysql://[URL_CRED]@db.host:3306/db" in text
        assert "secret" not in text

    def test_cookie_header(self):
        text, n = redact("Set-Cookie: session=abc123; HttpOnly\nnext line")
        assert n == 1
        assert "Set-Cookie: [COOKIE]" in text
        assert "abc123" not in text

    def test_cookie_curl_verbose_prefix(self):
        text, n = redact("< Set-Cookie: session=abc123; HttpOnly")
        assert n == 1
        assert "< Set-Cookie: [COOKIE]" in text  # curl prefix preserved
        assert "abc123" not in text

    def test_cookie_json_embedded(self):
        text, n = redact('{"headers": {"cookie": "session=abc123"}}')
        assert n == 1
        assert '"cookie": "[COOKIE]"' in text
        assert "abc123" not in text

    def test_bearer_token(self):
        text, n = redact("Authorization: Bearer abcdef123456.token-payload")
        assert n == 1
        assert "Bearer [TOKEN]" in text
        assert "abcdef123456.token-payload" not in text

    def test_jwt(self):
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.SflKxwRJSMeKKF2Q"  # gitleaks:allow -- synthetic fixture
        text, n = redact(f"token is {jwt}")
        assert n == 1
        assert "[TOKEN]" in text
        assert "eyJzdWIiOiIxMjM0In0" not in text

    def test_api_key_prefixes(self):
        cases = [
            "sk-proj-abc123def456ghi789",
            "sk-ant-api03-abcdefghijklmnop",
            "AKIAIOSFODNN7EXAMPLE",
            "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij",
            "xoxb-1234567890-abcdefghijkl",
            "AIzaSyD4iKvP3zH9xQwErTyUiOpAsDfGhJkLzX",
            "glpat-abcdefghij1234567890",  # gitleaks:allow -- synthetic fixture
            "SG.abcdefghij1234567890.abcdefghij1234567890",
        ]
        for key in cases:
            text, n = redact(f"key={key}")
            assert n == 1, key
            assert "[API_KEY]" in text, key
            assert key not in text, key

    def test_email(self):
        text, n = redact("contact admin@example.com for details")
        assert n == 1
        assert "[EMAIL]" in text
        assert "admin@example.com" not in text

    def test_long_number(self):
        # UnionPay-style 16 digits outside the epoch guard windows
        text, n = redact("card 6222021234567890 exp 10/28")
        assert n == 1
        assert "[LONG_NUMBER]" in text
        assert "6222021234567890" not in text

    def test_high_entropy_id(self):
        token = "Ab3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3yZ5a7c9"  # 40 chars mixed case; gitleaks:allow -- synthetic fixture
        text, n = redact(f"session token {token}")
        assert n == 1
        assert "[HIGH_ENTROPY_ID]" in text
        assert token not in text


class TestFalsePositiveCorpus:
    def test_uuid_untouched(self):
        s = "session id 550e8400-e29b-41d4-a716-446655440000 ok"
        assert redact(s) == (s, 0)

    def test_git_hash_untouched(self):
        s = "revert commit 1fa9b0d3f5e2a4c6b8d0e1f3a5b7c9d0e2f4a6b8"
        assert redact(s) == (s, 0)

    def test_sha256_hex_untouched(self):
        digest = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        assert redact(f"sha256 {digest}") == (f"sha256 {digest}", 0)

    def test_ports_and_ips_untouched(self):
        s = "listen 127.0.0.1:8080 and 0.0.0.0:443"
        assert redact(s) == (s, 0)

    def test_epoch_timestamps_untouched(self):
        s = "ms=1764117600123 us=1764117600000000 ns=1764117600000000000"
        assert redact(s) == (s, 0)

    def test_short_numbers_untouched(self):
        s = "order 123456 batch 42 size 1099511627776"  # 12 digits max below 15
        assert redact(s) == (s, 0)

    def test_ssh_style_password_not_email_false_flag(self):
        # Documented limitation: user:pass@host without scheme leaks the
        # password half; the EMAIL rule must not misfire on 'pass@host'
        s = "ssh admin:hunter2@192.0.2.1"
        assert redact(s) == (s, 0)

    def test_plain_code_untouched(self):
        s = "cookie = parse(header)\nredis.set(key, value, ex=3600)"
        assert redact(s) == (s, 0)

    def test_bearer_prose_untouched(self):
        s = "he is the bearer of good news today"
        assert redact(s) == (s, 0)


class TestOrderingAndIdempotence:
    def test_pem_body_not_double_counted(self):
        # PEM base64 body lines here are 40-char mixed alphabet -- genuinely within
        # HIGH_ENTROPY range (>=32), so reversing the rule order would yield count 2
        # (HIGH_ENTROPY first, then PRIVATE_KEY over the mangled body). count == 1
        # therefore really proves PRIVATE_KEY shields HIGH_ENTROPY.
        pem = (
            "-----BEGIN PRIVATE KEY-----\n"  # gitleaks:allow -- synthetic fixture
            "MIIBOg09AAbCa1OfdGlBa64edPUMIIBOg09AAbCa\n"
            "-----END PRIVATE KEY-----"
        )
        _, n = redact(pem)
        assert n == 1

    def test_idempotent_second_pass(self):
        sample = (
            "key=sk-proj-abc123def456ghi789 mail admin@example.com "  # gitleaks:allow -- synthetic fixture
            "card 6222021234567890 "
            "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.SflKxwRJSMeKKF2Q "  # gitleaks:allow -- synthetic fixture
            "url mysql://admin:secret@db.host:3306/db\n"
            "Set-Cookie: session=abc123; HttpOnly\n"
            "< Cookie: session=def456\n"
            '{"headers": {"cookie": "session=ghi789"}}\n'
            "Authorization: Bearer abcdef123456.token-payload"
        )
        once, n1 = redact(sample)
        twice, n2 = redact(once)
        assert n1 >= 9
        assert n2 == 0
        assert twice == once


class TestCallLlmIntegration:
    def _svc(self, enabled: bool) -> ConsolidationService:
        svc = ConsolidationService.__new__(ConsolidationService)
        svc._usage = None
        svc._redact_enabled = enabled
        client = MagicMock()
        resp = MagicMock()
        resp.usage = None
        resp.choices[0].message.content = "{}"
        client.chat.completions.create.return_value = resp
        svc._llm = (client, "model", 1000)
        return svc, client

    def test_enabled_masks_prompt(self):
        svc, client = self._svc(True)
        svc._call_llm("extract key sk-proj-abc123def456ghi789 and admin@example.com")
        sent = client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert "sk-proj-abc123def456ghi789" not in sent
        assert "admin@example.com" not in sent
        assert "[API_KEY]" in sent
        assert "[EMAIL]" in sent

    def test_disabled_verbatim(self):
        svc, client = self._svc(False)
        prompt = "extract key sk-proj-abc123def456ghi789 and admin@example.com"
        svc._call_llm(prompt)
        sent = client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
        assert sent == prompt


class TestConfigWiring:
    """Production __init__ must wire consolidation.redaction.enabled into
    _redact_enabled -- the __new__-based integration tests above would not
    catch a deleted or renamed assignment line."""

    @staticmethod
    def _stub_service():
        return SimpleNamespace(_storage=None, _canonical_user_id="default")

    def test_enabled_from_config(self):
        cfg = SimpleNamespace(consolidation={"redaction": {"enabled": True}})
        svc = ConsolidationService(cfg, self._stub_service(), device_id="t")
        assert svc._redact_enabled is True

    def test_default_disabled_when_key_absent(self):
        cfg = SimpleNamespace(consolidation={})
        svc = ConsolidationService(cfg, self._stub_service(), device_id="t")
        assert svc._redact_enabled is False


class TestSharedConfigAndMessageHelper:
    def test_redaction_enabled_precedence_and_legacy_alias(self):
        assert redaction_enabled(None) is False
        assert redaction_enabled(SimpleNamespace()) is False
        assert redaction_enabled(SimpleNamespace(redaction={"enabled": True})) is True
        assert redaction_enabled(SimpleNamespace(consolidation={"redaction": {"enabled": True}})) is True
        assert (
            redaction_enabled(
                SimpleNamespace(redaction={"enabled": False}, consolidation={"redaction": {"enabled": True}})
            )
            is False
        )

    def test_redact_messages_recursive_copy_without_mutation(self):
        original = [
            {"role": "user", "content": [{"type": "text", "text": _SECRET}]},
            {"role": "assistant", "content": "plain"},
        ]
        redacted, n = redact_messages(original)
        assert n == 2
        assert "[API_KEY]" in redacted[0]["content"][0]["text"]
        assert "[EMAIL]" in redacted[0]["content"][0]["text"]
        assert redacted[1]["content"] == "plain"
        assert original[0]["content"][0]["text"] == _SECRET

    def test_memory_service_config_wiring_top_level_and_legacy(self, tmp_path, monkeypatch):
        svc, _, _ = _memory_svc(tmp_path, monkeypatch)
        assert svc._is_redaction_enabled() is True

        svc2 = MemoryService.__new__(MemoryService)
        svc2._config = SimpleNamespace(consolidation={"redaction": {"enabled": True}})
        assert svc2._is_redaction_enabled() is True

        svc3 = MemoryService.__new__(MemoryService)
        svc3._config = SimpleNamespace(redaction={"enabled": True})
        assert svc3._is_redaction_enabled() is True


class TestWritePathRedaction:
    @pytest.mark.asyncio
    async def test_add_messages_redacts_mem0_input_but_raw_session_stays_verbatim(self, tmp_path, monkeypatch):
        svc, spy, storage = _memory_svc(tmp_path, monkeypatch)
        out = await svc.add_messages(
            messages=[{"role": "user", "content": _SECRET}],
            user_id="u",
            session_id="ses_redact",
            infer=False,
        )
        sent = spy.calls[0]["messages"][0]["content"]
        assert "[API_KEY]" in sent and "[EMAIL]" in sent
        assert "sk-proj-abc123def456ghi789" not in sent
        assert "admin@example.com" not in sent
        async with storage.open(out["session_path"]) as f:
            raw = json.loads(f.read().decode("utf-8"))
        assert raw["messages"][0]["content"] == _SECRET

    @pytest.mark.asyncio
    async def test_add_messages_redacts_request_metadata_copy(self, tmp_path, monkeypatch):
        svc, spy, _ = _memory_svc(tmp_path, monkeypatch)
        metadata = {"note": _SECRET, "nested": {"items": [_SECRET]}}
        await svc.add_messages(
            messages=[{"role": "user", "content": "hello"}],
            user_id="u",
            session_id="ses_meta",
            infer=False,
            request_metadata=metadata,
        )
        sent_meta = spy.calls[0]["metadata"]
        assert "sk-proj-abc123def456ghi789" not in str(sent_meta)
        assert "admin@example.com" not in str(sent_meta)
        assert "[API_KEY]" in sent_meta["note"]
        assert "[EMAIL]" in sent_meta["nested"]["items"][0]
        assert metadata["note"] == _SECRET

    @pytest.mark.asyncio
    async def test_add_messages_infer_redacted_and_disabled_verbatim(self, tmp_path, monkeypatch):
        svc, spy, _ = _memory_svc(tmp_path, monkeypatch)
        await svc.add_messages(
            messages=[{"role": "user", "content": _SECRET}], user_id="u", session_id="ses_infer", infer=True
        )
        sent = spy.calls[0]["messages"][0]["content"]
        assert "[API_KEY]" in sent and "[EMAIL]" in sent

        svc_off, spy_off, _ = _memory_svc(tmp_path / "off", monkeypatch, redaction_yaml="redaction:\n  enabled: false")
        await svc_off.add_messages(
            messages=[{"role": "user", "content": _SECRET}], user_id="u", session_id="ses_off", infer=False
        )
        assert spy_off.calls[0]["messages"][0]["content"] == _SECRET

    @pytest.mark.asyncio
    async def test_knowledge_import_redacts_chunks_but_keeps_source_document(self, tmp_path, monkeypatch):
        svc, spy, storage = _memory_svc(tmp_path, monkeypatch)
        doc = "# Sensitive note\n\n" + (_SECRET + " ") * 8
        result = await svc.import_knowledge_doc(source="secret.md", data=doc, user_id="u", infer=False)
        assert spy.calls
        for call in spy.calls:
            content = call["messages"][0]["content"]
            assert "sk-proj-abc123def456ghi789" not in content
            assert "admin@example.com" not in content
            assert "[API_KEY]" in content and "[EMAIL]" in content
        async with storage.open(result["s3_path"]) as f:
            assert f.read().decode("utf-8") == doc

    @pytest.mark.asyncio
    async def test_upsert_managed_card_redacts_payload_and_hash(self, tmp_path, monkeypatch):
        svc, _, _ = _memory_svc(tmp_path, monkeypatch)

        class _Embedder:
            def embed(self, text, action):
                return [0.1] * 4

        class _VS:
            def __init__(self):
                self.upserts = []

            def upsert(self, vectors, payloads, ids):
                self.upserts.append(payloads[0])

        vs = _VS()
        monkeypatch.setattr(svc, "_memory", SimpleNamespace(embedding_model=_Embedder(), vector_store=vs))
        metadata = {"type": "task", "pending": [_SECRET], "blocker": _SECRET}
        await svc.upsert_managed_card("default", "card-redact", _SECRET, metadata)
        payload = vs.upserts[0]
        assert "sk-proj-abc123def456ghi789" not in payload["data"]
        assert "admin@example.com" not in payload["data"]
        assert "[API_KEY]" in payload["data"] and "[EMAIL]" in payload["data"]
        assert "sk-proj-abc123def456ghi789" not in str(payload["pending"])
        assert "[EMAIL]" in payload["blocker"]
        assert payload["hash"] == hashlib.md5(payload["data"].encode()).hexdigest()
        assert metadata["pending"][0] == _SECRET

    @pytest.mark.asyncio
    async def test_update_memory_redacts_replacement_text_and_metadata(self, tmp_path, monkeypatch):
        svc, spy, _ = _memory_svc(tmp_path, monkeypatch)
        await svc.update_memory("mem-1", text=_SECRET, metadata={"tags": ["t"], "note": _SECRET})
        sent = spy.updates[0]
        assert sent["memory_id"] == "mem-1"
        assert "[API_KEY]" in sent["text"] and "[EMAIL]" in sent["text"]
        assert sent["metadata"]["tags"] == ["t"]
        assert "sk-proj-abc123def456ghi789" not in sent["metadata"]["note"]

    @pytest.mark.asyncio
    async def test_consolidation_direct_write_redacts_for_test_double(self):
        spy = _spy_memory()
        service = SimpleNamespace(
            _storage=None,
            _canonical_user_id="default",
            _memory=spy,
        )
        cfg = SimpleNamespace(consolidation={}, redaction={"enabled": True})
        svc = ConsolidationService(cfg, service, device_id="t")
        await svc._write_memory(
            messages=[{"role": "user", "content": _SECRET}],
            user_id="default",
            infer=False,
            metadata={"type": "rule"},
        )
        sent = spy.calls[0]["messages"][0]["content"]
        assert "[API_KEY]" in sent and "[EMAIL]" in sent
        assert "sk-proj-abc123def456ghi789" not in sent


class TestLlmEgressRedaction:
    @pytest.mark.asyncio
    async def test_suggest_tags_redacts_prompt_without_openai_wrapper(self, tmp_path, monkeypatch):
        svc, _, _ = _memory_svc(tmp_path, monkeypatch)
        calls = []

        class _TagLLM:
            def generate_response(self, **kwargs):
                calls.append(kwargs)
                return '{"tags": [["safe"]]}'

        monkeypatch.setattr(svc, "_memory", SimpleNamespace(llm=_TagLLM()))
        await svc._suggest_tags([_SECRET[:120]])
        content = calls[0]["messages"][0]["content"]
        assert "[API_KEY]" in content and "[EMAIL]" in content
        assert "sk-proj-abc123def456ghi789" not in content

    def test_mem0_llm_wrapper_redacts_and_updates_existing_wrapper(self):
        calls = []

        class _Completions:
            def create(self, *args, **kwargs):
                calls.append(kwargs)
                return SimpleNamespace(usage=None, choices=[])

        completions = _Completions()
        llm = SimpleNamespace(client=SimpleNamespace(chat=SimpleNamespace(completions=completions)))
        assert instrument_mem0_llm(llm, None, redact_enabled=True) is True
        completions.create(model="m", messages=[{"role": "user", "content": _SECRET}])
        sent = calls[0]["messages"][0]["content"]
        assert "[API_KEY]" in sent and "[EMAIL]" in sent
        assert "sk-proj-abc123def456ghi789" not in sent

        assert instrument_mem0_llm(llm, None, redact_enabled=False) is True
        completions.create(model="m", messages=[{"role": "user", "content": _SECRET}])
        assert calls[1]["messages"][0]["content"] == _SECRET

    def test_non_openai_provider_generate_response_still_redacted(self):
        calls = []

        class _OtherProviderLLM:
            def generate_response(self, messages, **kwargs):
                calls.append(messages)
                return "{}"

        llm = _OtherProviderLLM()
        assert instrument_mem0_llm(llm, None, redact_enabled=True) is False
        llm.generate_response([{"role": "user", "content": _SECRET}])
        sent = calls[0][0]["content"]
        assert "[API_KEY]" in sent and "[EMAIL]" in sent
        assert "sk-proj-abc123def456ghi789" not in sent

        keyword_calls = []

        class _KeywordOnlyLLM:
            def generate_response(self, **kwargs):
                keyword_calls.append(kwargs["messages"])
                return "{}"

        kw_llm = _KeywordOnlyLLM()
        instrument_mem0_llm(kw_llm, None, redact_enabled=True)
        kw_llm.generate_response(messages=[{"role": "user", "content": _SECRET}])
        assert "sk-proj-abc123def456ghi789" not in keyword_calls[0][0]["content"]
