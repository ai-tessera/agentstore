"""Typed-placeholder redaction (config-gated LLM egress masking)

Covers: each of the 8 rule classes (positive), false-positive corpus
(UUID / git hash / SHA-256 / ports / epoch timestamps / plain text),
idempotence, rule-ordering shield (PEM body not double-counted by
HIGH_ENTROPY), and _call_llm integration (enabled masks, disabled verbatim).
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from agentstore.consolidation_service import ConsolidationService
from agentstore.redaction import redact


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
