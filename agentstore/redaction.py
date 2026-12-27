"""Typed-placeholder redaction for LLM egress and memory writes (config-gated, default off)

Masks credentials and sensitive identifiers before content leaves for any LLM
or before derived memory text is written to the vector store. Raw session and
knowledge-source evidence objects stay verbatim (the bucket ACL is the trust
boundary), preserving traceability for refs.

Eight ordered classes (order matters -- earlier rules shield later ones from
misclassification):
  1. [PRIVATE_KEY]     PEM private key blocks (must run before HIGH_ENTROPY:
                       the base64 body is high-entropy text)
  2. [URL_CRED]        scheme://user:pass@ authority credentials (bracket chars
                       excluded so the placeholder itself is idempotent)
  3. [COOKIE]          Cookie / Set-Cookie headers: line form (optionally with
                       curl -v '<'/'>' prefix) and JSON-quoted form
                       ("cookie": "..."); colon required so `cookie = parse(...)`
                       code lines are untouched
  4. [TOKEN]           Bearer tokens (>= 8 chars so prose like "bearer of good
                       news" is untouched) and standalone JWTs (eyJ anchor)
  5. [API_KEY]         Known API key prefixes (sk-, sk-ant-, AKIA, ghp_/gho_/
                       ghu_/ghs_/ghr_, xox[baprs]-, AIza, glpat-, SG.)
  6. [EMAIL]           RFC-loose emails; negative lookbehind on ':' avoids
                       eating the password half of user:pass@host (URL_CRED
                       handles that form first)
  7. [LONG_NUMBER]     15-19 digit runs, except plausible epoch timestamps
                       (us 1e15..3e15, ns 1e18..3e18) so log timestamps survive
  8. [HIGH_ENTROPY_ID] >=32-char url-safe-alphabet strings requiring BOTH upper
                       and lower case -- deliberately lets all-lowercase git
                       hashes (40 hex), SHA-256 digests and hyphenated UUIDs
                       pass, trading a documented false-negative hole
                       (pure-hex secrets) for not wrecking debugging context

Known limitations (v1):
  - ssh-style user@host:password without scheme:// leaks the password half;
    the same (?<!:) lookbehind also lets mailto: and other colon-adjacent
    email forms (email:x@y.z without space) escape -- deliberate trade:
    protecting the password half of user:pass@host is worth more than
    masking low-sensitivity addresses in those positions
  - base64 secrets containing '/' '+' '=' fragment at word boundaries and may
    escape HIGH_ENTROPY_ID (url-safe alphabet forms like JWT/AWS do match)
  - 16-19 digit identifiers inside the epoch guard windows (e.g. MasterCard
    2-series within the microsecond window) escape LONG_NUMBER
  - camelCase identifier runs >= 32 chars with mixed case are false-positive
    collateral (typed placeholder preserves the fact an ID existed)

Usage:
    from .redaction import redact, redact_messages, redaction_enabled
    text, n = redact(prompt)
    messages, n = redact_messages(messages)
"""

from __future__ import annotations

import re

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s\[\]]+@")
_COOKIE_LINE_RE = re.compile(r"(?im)^(\s*[<>]?\s*)(cookie|set-cookie)\s*:\s*(?!\s*\[COOKIE\]).+$")
_COOKIE_JSON_RE = re.compile(r"(?i)([\"'](?:cookie|set-cookie)[\"']\s*:\s*[\"'])(?!\[COOKIE\])[^\"'\n]*([\"'])")
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_API_KEY_RE = re.compile(
    r"\b(?:sk-(?:ant-)?[A-Za-z0-9_-]{10,}|AKIA[0-9A-Z]{16}|gh[opsur]_[A-Za-z0-9]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{20,}|glpat-[A-Za-z0-9_-]{10,}|"
    r"SG\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
)
_EMAIL_RE = re.compile(r"(?<!:)\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_LONG_NUMBER_RE = re.compile(r"\b\d{15,19}\b")
_HIGH_ENTROPY_RE = re.compile(r"\b(?=[A-Za-z0-9_-]*[A-Z])(?=[A-Za-z0-9_-]*[a-z])[A-Za-z0-9_-]{32,}\b")

# Epoch guard windows for LONG_NUMBER (unix microseconds 2001..2095, nanoseconds)
_US_RANGE = (1_000_000_000_000_000, 3_000_000_000_000_000)
_NS_RANGE = (1_000_000_000_000_000_000, 3_000_000_000_000_000_000)


def _is_epoch_timestamp(digits: str) -> bool:
    n = int(digits)
    return _US_RANGE[0] <= n < _US_RANGE[1] or _NS_RANGE[0] <= n < _NS_RANGE[1]


def redact(text: str) -> tuple[str, int]:
    """Replace sensitive spans with typed placeholders.

    Returns (redacted_text, span_count). Deterministic regex rules only --
    no LLM, no entropy computation. Idempotent: redact(redact(x)) == redact(x)
    with a second-pass count of 0.
    """
    count = 0
    text, n = _PRIVATE_KEY_RE.subn("[PRIVATE_KEY]", text)
    count += n
    text, n = _URL_CRED_RE.subn(r"\1[URL_CRED]@", text)
    count += n
    text, n = _COOKIE_LINE_RE.subn(lambda m: m.group(1) + m.group(2) + ": [COOKIE]", text)
    count += n
    text, n = _COOKIE_JSON_RE.subn(lambda m: m.group(1) + "[COOKIE]" + m.group(2), text)
    count += n
    text, n = _BEARER_RE.subn(r"\1 [TOKEN]", text)
    count += n
    text, n = _JWT_RE.subn("[TOKEN]", text)
    count += n
    text, n = _API_KEY_RE.subn("[API_KEY]", text)
    count += n
    text, n = _EMAIL_RE.subn("[EMAIL]", text)
    count += n
    hits = 0

    def _long_number_repl(m: re.Match) -> str:
        nonlocal hits
        if _is_epoch_timestamp(m.group(0)):
            return m.group(0)
        hits += 1
        return "[LONG_NUMBER]"

    text = _LONG_NUMBER_RE.sub(_long_number_repl, text)
    count += hits
    text, n = _HIGH_ENTROPY_RE.subn("[HIGH_ENTROPY_ID]", text)
    count += n
    return text, count


def redact_messages(value):
    """Recursively redact strings in message/content payloads.

    Accepts a string, list, tuple, or dict (OpenAI/mem0 message shapes) and
    returns (redacted_copy, span_count) without mutating the input.
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        out = []
        count = 0
        for item in value:
            redacted, n = redact_messages(item)
            out.append(redacted)
            count += n
        return out, count
    if isinstance(value, tuple):
        out = []
        count = 0
        for item in value:
            redacted, n = redact_messages(item)
            out.append(redacted)
            count += n
        return tuple(out), count
    if isinstance(value, dict):
        out = {}
        count = 0
        for key, item in value.items():
            redacted, n = redact_messages(item)
            out[key] = redacted
            count += n
        return out, count
    return value, 0


def redaction_enabled(config) -> bool:
    """Resolve the shared redaction switch from config.

    Precedence: top-level `redaction.enabled`, then the legacy
    `consolidation.redaction.enabled` key. Defaults to False.
    """
    if config is None:
        return False

    def _get(obj, key):
        if isinstance(obj, dict):
            return obj.get(key)
        return getattr(obj, key, None)

    top = _get(config, "redaction")
    if isinstance(top, bool):
        return top
    if isinstance(top, dict) and "enabled" in top:
        return bool(top.get("enabled"))

    consolidation = _get(config, "consolidation")
    if isinstance(consolidation, dict):
        legacy = consolidation.get("redaction")
        if isinstance(legacy, dict) and "enabled" in legacy:
            return bool(legacy.get("enabled"))
    return False
