"""Profile layer (phase 2, pland #34): per-entity persona pages distilled from flat memories.

v1 scope (phase-2 soft-signal refinement spec):
- entity_key = normalized speaker name from recall-track message prefixes ("Name: text");
  entities are aggregated per app_id namespace (benchmark conversations stay separated;
  production user-page track is a later increment).
- A page is generated only when the entity has >= min_mentions fact memories in the pool,
  and stored as metadata.type="profile" (enough evidence) or "candidate" (thin evidence —
  governance promote/drop cycle arrives with the retrieval bucketing increment).
- Regeneration is driven by a fingerprint of the supporting memory ids (dirty-when-changed),
  with supersede-by-replacement semantics (delete old page fail-closed, then add new).

Design constraint from phase 1 (exp-trait1 NEGATIVE): profile pages must NOT live in the same
retrieval top-k as facts — the retrieval bucketing increment keeps them in a separate channel.
"""

import json
import re

PROFILE_PROMPT_VERSION = "pf1"

# "Caroline: ..." style prefixes in recall-track messages (benchmark dialogs / person-person
# sessions). Two capitalized words max ("Mary Jane:"), excludes role artifacts.
_SPEAKER_PREFIX_RE = re.compile(r"^([A-Z][A-Za-z]{1,18}(?:\s[A-Z][a-z]{1,18})?):\s", re.M)
_EXCLUDED_PREFIX_NAMES = {"User", "Assistant", "System", "Human", "AI"}

MANAGED_TYPES = {"episode", "rule", "task", "profile", "candidate", "knowledge"}


def normalize_entity_key(name: str) -> str:
    """v1 entity key: case/whitespace normalization only (octop-style alias resolution is v1.5)."""
    return re.sub(r"\s+", " ", name.strip()).lower()


def extract_speaker_counts(messages: list[dict]) -> dict[str, int]:
    """Count 'Name:' prefixes across raw recall messages (roster candidates)."""
    counts: dict[str, int] = {}
    for m in messages:
        content = m.get("content", "") if isinstance(m, dict) else ""
        if not isinstance(content, str):
            continue
        for match in _SPEAKER_PREFIX_RE.finditer(content):
            name = match.group(1)
            if name not in _EXCLUDED_PREFIX_NAMES:
                counts[name] = counts.get(name, 0) + 1
    return counts


def _mention_re(name: str) -> re.Pattern:
    return re.compile(r"\b" + re.escape(name) + r"\b")


def entity_mentions(memories: list[dict], name: str) -> list[dict]:
    """Memories mentioning the entity (word-boundary, case-sensitive — names are proper nouns)."""
    pat = _mention_re(name)
    return [m for m in memories if pat.search(m.get("memory", ""))]


def build_profile_prompt(entity_name: str, memory_texts: list[str]) -> str:
    """JSON-out profile distillation prompt. False-positive-averse (same discipline as the
    reverted phase-1 directive): evidence required, hedge + anchor, drop-if-unsure."""
    lines = "\n".join(f"[{i}] {t}" for i, t in enumerate(memory_texts))
    return f"""You are distilling a persona profile for ONE person from memory notes extracted from past conversations.

Person: {entity_name}

Memory notes (indexed):
{lines}

Task: write the STABLE traits, dispositions, and life circumstances of {entity_name} that these notes support.

Hard rules:
1. EVIDENCE REQUIRED — every trait must cite supporting note indices ("evidence": [i, j]).
   Never infer from absence, jokes, hypotheticals, or a single ambiguous remark.
2. HEDGE AND ANCHOR — phrase each trait with a hedge ("appears", "seems", "likely") and keep
   the evidence anchor inline, e.g. "Caroline appears religious (attends church every Wednesday)".
3. PATTERNS OVER INCIDENTS — a trait needs a repeated pattern or an explicit self-description;
   a single incident is not a trait.
4. DROP IF UNSURE — when in doubt, omit the trait. Fewer well-supported traits beat many speculative ones.
5. Cover, when supported: personality/values, lifestyle patterns, financial situation,
   religiosity/worldview, health tendencies, career disposition, relationships, recurring interests.
6. LENGTH — at most 8 traits; the whole profile must stay under 1200 characters (compact pages
   fit the retrieval budget).

Return pure JSON only:
{{"headline": "<=30 chars one-line persona summary",
  "traits": [{{"trait": "hedged trait with inline evidence anchor",
              "confidence": "high|medium|low", "evidence": [0, 3]}}]}}"""


def parse_profile_output(text: str) -> dict | None:
    """Parse the LLM JSON output; None on any malformation (fail-closed)."""
    try:
        start = text.find("{")
        end = text.rstrip().rfind("}")
        if start < 0 or end <= start:
            return None
        data = json.loads(text[start : end + 1])
        traits = data.get("traits")
        if not isinstance(traits, list):
            return None
        clean = []
        for t in traits:
            if (
                isinstance(t, dict)
                and isinstance(t.get("trait"), str)
                and t["trait"].strip()
                and t.get("confidence") in ("high", "medium", "low")
                and isinstance(t.get("evidence"), list)
                and all(isinstance(i, int) for i in t["evidence"])
            ):
                clean.append(
                    {
                        "trait": t["trait"].strip(),
                        "confidence": t["confidence"],
                        "evidence": sorted({i for i in t["evidence"] if i >= 0}),
                    }
                )
        return {"headline": str(data.get("headline", ""))[:80], "traits": clean}
    except (json.JSONDecodeError, AttributeError, TypeError):
        return None


def classify_profile(parsed: dict, min_evidence: int) -> str:
    """profile vs candidate: needs >= min_evidence distinct supporting notes and at least one
    medium+ confidence trait; otherwise 'candidate' (thin evidence, kept out of retrieval)."""
    evidence_ids = {i for t in parsed["traits"] for i in t["evidence"]}
    strong = any(t["confidence"] in ("high", "medium") for t in parsed["traits"])
    return "profile" if (len(evidence_ids) >= min_evidence and strong) else "candidate"


def render_profile_text(entity_name: str, parsed: dict) -> str:
    """The stored memory text: headline + hedged trait bullets (machine-detectable hedges)."""
    lines = [f"Persona profile for {entity_name}: {parsed['headline']}".rstrip()]
    for t in parsed["traits"]:
        lines.append(f"- [{t['confidence']}] {t['trait']}")
    return "\n".join(lines)


def profile_fingerprint(memory_ids: list[str], prompt_version: str = PROFILE_PROMPT_VERSION) -> str:
    """Dirty-detection fingerprint over the supporting memory id set (order-independent).

    prompt_version participates so prompt changes invalidate all existing pages and trigger
    regeneration (e.g. the 2026-11-16 length-cap rule superseding overlong first-gen pages).
    """
    import hashlib

    return hashlib.md5((prompt_version + "|" + "|".join(sorted(memory_ids))).encode()).hexdigest()
