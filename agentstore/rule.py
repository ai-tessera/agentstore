"""AgentStore rule generalization: cross-topic episode patterns abstracted into reusable rules (p6-s3 / v2)

Design decisions (adapted to this project, not copied):
- Rule = cross-episode generalized common pattern (episode = individual case "what happened", rule = "what to do for
such things going forward")
- Schema: required rule/polarity/refs — polarity deterministically resolved from episode outcome convention words in
cluster
  (no LLM involved); refs deterministically collected during clustering; LLM only produces rule text and topic
- Deterministic gates first (octop 6.2 clear separation): cluster &gt;=3, same polarity (mixed cluster rejected),
fingerprint idempotent,
  existing rules merged refs — all pure rules, no LLM; LLM only does 1 text generalization per cluster
- Book §5.3 "success→skill/failure→rule" implemented as polarity: positive=success pattern / warning=pitfall alert;
  mixed polarity cluster=contradictory evidence, skip directly (wrong record > status quo)
- Not copying Voyager executable skills (no verification environment): rules are prompt-level thought templates,
  &gt;=3 same-topic episode occurrences serve as proxy for "verification"
- Generalization writing: decontextualize (specific paths/names → categories) but error codes/config keys/command names
preserved verbatim
  (same principle as episode anti-dilution; verbatim error codes turn rules into status retrieval keys for error hooks)
"""

import hashlib
import json
import logging
import re

from .episode import _extract_json_array

logger = logging.getLogger(__name__)

# Generalization prompt version: increment when upgrading prompt, consolidation state uses this to trigger
# re-generalization
RULE_PROMPT_VERSION = "rl2"
DIRECTIVE_PROMPT_VERSION = "dr1"

POLARITY_POSITIVE = "positive"  # success pattern (reusable practice)
POLARITY_WARNING = "warning"  # pitfall alert (failure solidification)
POLARITY_RECOVERY = "recovery"  # troubleshooting path (failure→success arc: symptom→root cause→verified fix)

GENERALIZE_PROMPT = """You are a coding experience rule generalizer. Below are {count} episodes on the same topic ({polarity_desc}).
Generalize them into **one** reusable rule.

Writing rules (4 requirements):
1. Identify the SHARED invariant across these episodes — what cause/effect repeats? Decontextualize variable
   details (paths, project names, people names) while keeping the pattern structure.
2. Self-contained trigger: "When ..., do ..." format, &lt;=80 characters, understandable without reading the episodes.
3. Preserve error codes, config keys, command names VERBATIM (e.g. "401 Unauthorized", "If-None-Match").
   Never generalize to vague terms like "auth error" or "config issue".
4. Only write what multiple episodes support. If a detail appears in only one episode, omit it.

If the episodes are too diverse and no invariant exists across &gt;=2 episodes, output an empty array [].

Output only a JSON array, nothing else:
[{{"rule": "rule text", "topic": "topic word (≤10 words)"}}]

{polarity_examples}

Same-topic episodes:
{episodes}"""

GENERALIZE_MULTI_PROMPT = """You are a coding experience rule generalizer. Below are {count} episodes ({polarity_desc}) clustered from a project,
they **do not all belong to the same topic** — you need to first group them by topic, then generate rules for each group.

Steps:
1. Read through episodes, identify groups of non-overlapping topic clusters (each &gt;=3 episodes). Scattered isolated episodes should be ignored.
2. Generate one rule for each group (&lt;=80 chars, self-contained trigger condition, error codes/commands preserved verbatim).
3. For each rule, list the episode indices (1-based) that support it.
4. Do not output rules for topics with <3 supporting episodes.
5. If no group has &gt;=3 episodes, output an empty array [].

Output only a JSON array, nothing else:
[
  {{"rule": "rule text", "topic": "topic word (≤10 words)", "member_indices": [1, 3, 5]}},
  ...
]

{polarity_examples}

Project episodes (with indices):
{episodes}"""

DIRECTIVE_PROMPT = """You are a user work pattern recognizer. Below are user work-style feedback entries that recurred across multiple independent sessions.
They are not all the same pattern — you need to first group by pattern, then generate rules for each recurring pattern (&gt;=3 occurrences).

Steps:
1. Read through all feedback, identify groups of non-overlapping pattern clusters (each &gt;=3 entries). Isolated single occurrences should be ignored.
2. Generate one rule for each group (&lt;=80 chars), format: "When needing to do X-type tasks, first do A then follow B" — self-contained trigger condition.
3. Decontextualize: replace specific project names/commits/filenames with category terms (e.g. "complex task", "code review", "prompt engineering"), but error codes/commands/config keys preserved verbatim.
4. For each rule, list the feedback entry indices (1-based) that support it.
5. Do not output rules for patterns with <3 supporting entries.

Output only a JSON array, nothing else:
[
  {{"rule": "rule text", "topic": "topic word (≤10 words)", "member_indices": [1, 3, 5]}},
  ...
]

User feedback (with indices):
{directives}"""

POLARITY_DESC = {
    POLARITY_POSITIVE: "all ended in success — generalize reusable practice",
    POLARITY_WARNING: "all ended in failure — generalize pitfall alert",
    POLARITY_RECOVERY: "failure and success coexist — generalize troubleshooting path: failure symptom → root cause → verified fix",
}

# Few-shot examples per polarity (o3 technique: showed the LLM exactly what output to model).
# Each example is compact to minimize prompt token overhead (<100 tokens per example).
POLARITY_EXAMPLES = {
    POLARITY_POSITIVE: """Example (positive, all success):
Input: 3 episodes about fixing CI build errors, all resolved by running "npm ci" before the build step.
Output: [{"rule": "When CI build fails with missing dependencies, run npm ci before the build step", "topic": "CI dep fix"}]
""",
    POLARITY_WARNING: """Example (warning, all failure):
Input: 4 episodes about untracked files breaking deploys, all caused by forgetting to "git clean -fd" before deploying.
Output: [{"rule": "When deploying, always clean untracked files first to avoid stale content contamination", "topic": "deploy cleanup"}]
""",
    POLARITY_RECOVERY: """Example (recovery, failure then success):
Input: 4 episodes where OOM kills forced service restarts, resolved by adding a memory limit flag to the systemd unit.
Output: [{"rule": "When service OOM-killed on restart, add memory limit flag to systemd unit", "topic": "OOM fix"}]
""",
}


def polarity_of(outcome: str) -> "str | None":
    """Deterministically resolve polarity from episode outcome text (episode prompt convention: starts with
    Success/Failure/Unfinished)

    Success→positive, Failure→warning, others (Unfinished/unable to determine)→None (excluded from polarity determination).
    """
    head = (outcome or "").strip()[:7]
    if head.startswith("Success"):
        return POLARITY_POSITIVE
    if head.startswith("Failure"):
        return POLARITY_WARNING
    return None


def cluster_polarity(episodes: list[dict]) -> "str | None":
    """Cluster-level polarity (v2.1, adjusted via eval measurements):

    - Determinable episodes all success → positive; all failure → warning
    - Success+Failure coexist → recovery ("troubleshooting path": same-topic first-step-misstep-then-fix is highest-value
    pattern,
      not contradictory evidence — contradiction rejection only applies when undeterminable episodes dominate)
    - Determinable episodes < 2 (all "Unfinished" type) → None (no generalization)
    """
    known = [p for p in (polarity_of(ep.get("outcome", "")) for ep in episodes) if p is not None]
    if len(known) < 2:
        return None
    if len(set(known)) == 1:
        return known[0]
    return POLARITY_RECOVERY


def cluster_fingerprint(member_ids: list[str]) -> str:
    """Cluster fingerprint: sorted member IDs hashed — idempotent key (same members don't re-generalize)"""
    payload = json.dumps(sorted(member_ids))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


# Anchor token patterns (anti-dilution enforcement on clustering side): error codes/identifiers/paths/backtick code/CJK
# 4-grams
_ANCHOR_PATTERNS = [
    re.compile(r"\b[1-5]\d{2}\s+[A-Z][A-Za-z ]+"),  # error codes: 401 Unauthorized
    re.compile(r"`[^`]{3,}`"),  # backtick code/config keys
    re.compile(r"\b[A-Za-z][\w.:/\\-]{6,}\b"),  # identifiers/paths/commands (≥7 chars)
]
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]{4,}")  # CJK long runs → sliding window 4-grams


def extract_anchor_tokens(text: str) -> set[str]:
    """Extract anchor tokens from episode text (discriminative signals: error codes/commands/config keys/idioms shared
    verbatim)

    CJK runs use sliding-window 4-grams (whole-string greedy match would make "finding port-occupying process" vs
    "port-occupying residual process" have empty intersection — same idiom embedded in different sentences must still hit).
    """
    tokens: set[str] = set()
    for pat in _ANCHOR_PATTERNS:
        tokens.update(m.group(0).strip("`") for m in pat.finditer(text or ""))
    for m in _CJK_RUN.finditer(text or ""):
        run = m.group(0)
        tokens.update(run[i : i + 4] for i in range(len(run) - 3))
    return tokens


def build_clusters(
    episodes: list[dict],
    neighbors_of,
    similarity: float,
    min_size: int,
    scene_gate: bool = True,
    anchor_df_ratio: float = 0.05,
) -> list[list[str]]:
    """In-scene nearest-neighbor union-find clustering (pure function, zero LLM)

    Each edge (a,b) must satisfy three gates simultaneously (solution to single-link chain → mega-cluster ballooning):
    1. Same scene (scene match: rules are project-level practices, no cross-project stitching) — scene_gate=False bypasses
    2. Mutual nearest neighbors (mutual top-k: a's neighbor table contains b AND b's contains a, bidirectional confirmation
    prevents one-way chain infection)
    3. **Rare anchor token** intersection non-empty (error codes/commands/idioms shared verbatim, AND the anchor's document
        frequency in current corpus DF ≤ max(min_size, int(N*anchor_df_ratio))) — ubiquitous anchors like "user asked"
        would glue entire corpus into mega-cluster, must be filtered; topical anchors (e.g. "prompt technique") retained

    Historical lesson (2026-11-09 production confirmed): previously had hi_similarity fallback (pair with no anchors but
    score >0.90 allowed) — in keyword mode BM25 raw scores all saturate to 1.0 via sigmoid, fallback == allow-all,
    97 auto_capture entries merged into 75 mega-clusters, 249 episodes merged into 185 mega-clusters,
    hence removed; pairs with no shared rare anchors never get an edge. Vector gate (cosine threshold) also confirmed
    infeasible via offline validation: e5-large within-cluster/between-cluster cosine distributions overlap (0.882 vs
    0.830~0.869), can't separate.

    episodes: [{"id", "text", "scene"}]; neighbors_of(id) -> [(nid, score)].
    Returns clusters with members ≥ min_size (sorted by size descending).
    """
    # Edge confirmation needs bidirectional queries, first materialize neighbor table into dict
    nbr_map = {e["id"]: {nid: s for nid, s in (neighbors_of(e["id"]) or [])} for e in episodes}
    anchors = {e["id"]: extract_anchor_tokens(e.get("text", "")) for e in episodes}
    scenes = {e["id"]: e.get("scene", "") for e in episodes}

    # Anchor rarity: DF ceiling = max(min_size, proportion term) — min_size floor because
    # a cluster with min_size members necessarily has shared anchor DF ≥ min_size, cap any smaller and clusters can
    # never form
    df: dict[str, int] = {}
    for toks in anchors.values():
        for tok in toks:
            df[tok] = df.get(tok, 0) + 1
    df_cap = max(min_size, int(len(episodes) * anchor_df_ratio))
    rare_anchors = {eid: {t for t in toks if df[t] <= df_cap} for eid, toks in anchors.items()}

    def edge_ok(a: str, b: str) -> bool:
        if scene_gate and scenes.get(a) != scenes.get(b):
            return False
        sa = nbr_map.get(a, {}).get(b)
        sb = nbr_map.get(b, {}).get(a)
        if sa is None or sb is None:
            return False  # not mutual nearest neighbors
        if min(sa, sb) < similarity:
            return False
        return bool(rare_anchors[a] & rare_anchors[b])

    parent = {e["id"]: e["id"] for e in episodes}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    ids = list(parent)
    for a in ids:
        for b in nbr_map.get(a, {}):
            if b in parent and edge_ok(a, b):
                ra, rb = find(a), find(b)
                if ra != rb:
                    parent[ra] = rb
    clusters: dict[str, list[str]] = {}
    for eid in ids:
        clusters.setdefault(find(eid), []).append(eid)
    big = [sorted(members) for members in clusters.values() if len(members) >= min_size]
    return sorted(big, key=len, reverse=True)


def _format_episodes(episodes: list[dict]) -> str:
    lines = []
    for i, ep in enumerate(episodes, 1):
        part = f"{i}. Goal: {ep['goal']}\n   Outcome: {ep['outcome']}"
        if ep.get("lesson"):
            part += f"\n   Lesson: {ep['lesson']}"
        lines.append(part)
    return "\n".join(lines)


def build_generalize_prompt(episodes: list[dict], polarity: str) -> str:
    return GENERALIZE_PROMPT.format(
        count=len(episodes),
        polarity_desc=POLARITY_DESC[polarity],
        polarity_examples=POLARITY_EXAMPLES.get(polarity, ""),
        episodes=_format_episodes(episodes),
    )


def build_multi_generalize_prompt(episodes: list[dict], polarity: str) -> str:
    return GENERALIZE_MULTI_PROMPT.format(
        count=len(episodes),
        polarity_desc=POLARITY_DESC[polarity],
        polarity_examples=POLARITY_EXAMPLES.get(polarity, ""),
        episodes=_format_episodes(episodes),
    )


def parse_generalization(llm_output: str, member_ids: list[str]) -> "tuple[dict | None, str | None]":
    """Parse and validate generalization output (reuses episode's JSON fault-tolerance/truncation rescue)

    Returns (rule, error). Rule guaranteed to have non-empty rule/topic fields; refs deterministically filled
    by caller (member_ids), not trusting LLM output references.

    Returns (None, None) for intentional empty-array [] sentinel (no invariant to generalize — the LLM
    correctly identified that these episodes don't share a reliable pattern).
    """
    data = _extract_json_array(llm_output)
    if data is None:
        return None, f"JSON parse failed: first 120 chars={llm_output[:120]!r}"
    if isinstance(data, list) and len(data) == 0:
        return None, None
    item = data[0]
    if not isinstance(item, dict):
        return None, "Generalization output is not an object"
    rule_text = str(item.get("rule") or "").strip()
    topic = str(item.get("topic") or "").strip()
    if not rule_text or not topic:
        return None, "Required fields missing (rule/topic)"
    if len(member_ids) < 2:
        return None, "refs fewer than 2 (caller guarantees cluster &gt;=3, defensive check here)"
    return {"rule": rule_text[:300], "topic": topic[:50]}, None


def compose_rule_text(rule: dict, polarity: str) -> str:
    """Rule storage text (retrieval surface + injection body); warning/recovery prefixed with corresponding marker"""
    tag = {POLARITY_WARNING: "[Pitfall Rule]", POLARITY_RECOVERY: "[Troubleshooting Rule]"}.get(polarity, "[Rule]")
    return f"{tag} {rule['rule']}\n(Topic: {rule['topic']})"


def _make_single_rule_list(
    result: "tuple[dict|None, str|None]", member_ids: list[str]
) -> "tuple[list[dict]|None, str|None]":
    """Convert parse_generalization's (rule, err) to multi format (list, err), for _generalize_multi unified consumption"""
    rule, err = result
    if err:
        return None, err
    if rule is None:
        return None, None
    return [{"rule": rule["rule"], "topic": rule["topic"], "refs": sorted(member_ids)}], None


def parse_multi_generalization(
    llm_output: str, member_ids: list[str], min_support: int = 3
) -> "tuple[list[dict] | None, str | None]":
    """Parse multi-rule generalization output (GENERALIZE_MULTI_PROMPT response)

    LLM output format: [{"rule", "topic", "member_indices": [1, 3, 5]}, ...]
    member_indices are 1-based, mapped to member_ids. Missing/unmappable member_indices
    use all member_ids (conservative: maximum support surface).

    Returns (rules, error). Each rule guaranteed: non-empty rule/topic, supporting episodes ≥ min_support.
    Returns (None, None) for intentional empty-array [] sentinel (no groups with ≥min_support episodes).
    """
    data = _extract_json_array(llm_output)
    if data is None:
        return None, f"JSON parse failed: first 120 chars={llm_output[:120]!r}"
    if isinstance(data, list) and len(data) == 0:
        return None, None
    results = []
    topics_seen = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        rule_text = str(item.get("rule") or "").strip()
        topic = str(item.get("topic") or "").strip()
        if not rule_text or not topic:
            continue
        if topic in topics_seen:
            continue  # topic dedup (LLM may produce duplicate topics)
        topics_seen.add(topic)
        indices = item.get("member_indices")
        if not (isinstance(indices, list) and all(isinstance(i, int) and 1 <= i <= len(member_ids) for i in indices)):
            continue  # member_indices missing/invalid: LLM didn't correctly output support relationship → skip
        refs = [member_ids[i - 1] for i in indices]
        if len(refs) < min_support:
            continue
        results.append({"rule": rule_text[:300], "topic": topic[:50], "refs": sorted(refs)})
    if not results:
        return None, f"No valid rules ({len(data)} raw items, none passed validation)"
    return results, None


def multi_rule_fingerprint(cluster_fp: str, topic: str) -> str:
    """Multi-rule fingerprint: cluster_fingerprint + topic → same cluster same topic idempotent"""
    return hashlib.sha1(f"{cluster_fp}::{topic}".encode()).hexdigest()[:16]


def normalize_topic(topic: str) -> str:
    """Topic normalization: strip whitespace/punctuation/lowercase for rule dedup topic-level comparison

    LLM regenerating the same rule may have surface topic drift ("BlueStore EIO handling" vs
    "BlueStore EIO handling"), normalized equality = same topic.
    """
    return re.sub(r"[\s\-_【】\[\]()（）:：,，.。]", "", topic).lower()


def topic_overlap(a: str, b: str) -> float:
    """Topic overlap: character-level overlap coefficient = |A∩B| / min(|A|,|B|)

    Measured (34 rules, including 3 rounds of regeneration copies) this metric perfectly separates duplicates from distinct
    rules:
    - Duplicate pairs ≥0.625 ("Extract script input validation"vs"UA script input validation"=0.625,
      "Skip file fallback"vs"Supplement skipped files"=0.667)
    - Same-domain different rules ≤0.5 ("Knowledge graph build failure"vs"Knowledge graph generation rule"=0.5)
    """
    ta, tb = normalize_topic(a), normalize_topic(b)
    if not ta or not tb:
        return 0.0
    sa, sb = set(ta), set(tb)
    return len(sa & sb) / min(len(sa), len(sb))
