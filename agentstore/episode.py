"""AgentStore episode extraction: session transcript clipping + five-tuple concise extraction + output parsing and validation (p6)

Design decisions:
- Episode = retrieval anchor + actionable lesson (not compressed archive); original session preserved verbatim in bucket, refs enable traceback
- Schema plan A: required goal/outcome (error codes verbatim), optional lesson (only with evidence)
- Clipping filter "drop content not events": all tool calls retain a one-line event marker (preserving causal chain),
  only drop the output body of read-only operations (the token bulk); write/edit/side-effect bash/errors all kept
- Events where no goal can be extracted are discarded (missing record ≤ status quo, wrong record > status quo)
"""

import json
import logging
import re

logger = logging.getLogger(__name__)

# Extraction prompt version: increment when upgrading prompt, consolidation state uses this to trigger re-extraction
PROMPT_VERSION = "ep1"

# Read-only/exploratory tools: keep event marker, drop output body
READONLY_TOOLS = {
    "read",
    "glob",
    "grep",
    "ls",
    "list",
    "webfetch",
    "websearch",
    "search_memories",
    "get_memories",
    "get_memory",
    "list_entities",
    "get_event_status",
    "session",
}
# Zero-information tools: skip even the event marker (pure noise)
SILENT_TOOLS = {"step-start", "step-finish", "todoread"}

MAX_TOOL_OUTPUT = 600  # output truncation for retained tools
MAX_TEXT_PART = 2000  # single text part truncation

# Chunking parameters (long session multi-chunk extraction, p8)
CHUNK_SIZE = 25_000  # single chunk target size (chars)
CHUNK_OVERLAP = 5_000  # inter-chunk overlap (chars), preserves cross-chunk context
MAX_CHUNKS = 6  # safety cap (exceeded chunks degrade to keep-head-keep-tail truncation)


def _goal_norm(goal: str) -> str:
    """Normalize goal text for dedup comparison (lowercase + strip whitespace + strip trailing punctuation)"""
    return re.sub(r"[.,;:!?]+$", "", goal.strip().lower().replace(" ", ""))


MAX_TRANSCRIPT = 150_000  # transcript hard cap (chunking fallback; beyond this keep-head-keep-tail degradation)

EXTRACT_PROMPT = """You are a coding session experience extractor. Extract "events worth remembering" (0 to many) from the session transcript below.

Worth remembering = encountered an error and fixed it / completed a clear task / made a key technical decision.
Small talk, pure exploration, or sessions without clear goals produce nothing (output empty array).

For each event, output three fields:
- goal (required): what they were trying to do, one sentence (discard events that can't produce a clear goal)
- outcome (required): how it went — Success/Failure/Unfinished + key evidence; when errors are involved, error codes and key error text must be preserved verbatim
- lesson (optional): one reusable lesson sentence. Must be strictly based on facts from the transcript; do not write this field without solid evidence, no fabrication

Output only a JSON array, nothing else. Example:
[{{"goal": "Fix login endpoint 401", "outcome": "Success: root cause was leftover old opencode.json in home dir overriding API key, resolved after removal (error text: 401 Unauthorized)", "lesson": "For 401, first check directory tree for leftover config files overriding credentials"}}, ...]

Session transcript:
{transcript}"""


def _clip_tool_part(part: dict) -> "str | None":
    """Tool call part → one-line event marker (drop content not event)

    Read-only tools drop output body; write/edit/bash etc. retain input and truncated output;
    Zero-information tools return None (skip).
    """
    tool = part.get("tool") or ""
    if not tool or tool in SILENT_TOOLS:
        return None
    state = part.get("state") or {}
    if not isinstance(state, dict):
        state = {}
    inp = state.get("input") or {}
    status = state.get("status", "")
    if not isinstance(inp, dict):
        # Some agents emit tool input as a raw string payload (e.g. codex function
        # call arguments arrive as a JSON string, and freeform tools pass plain
        # text). Without this guard one such part kills the whole consolidation
        # round ('str' object has no attribute 'get', 2026-11-20 incident).
        inp = {"command": inp} if isinstance(inp, str) else {}

    # Input summary: key params like command/path/pattern
    brief = ""
    for key in ("command", "filePath", "path", "pattern", "query", "url", "description"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            brief = v.strip()[:200]
            break

    if tool in READONLY_TOOLS:
        return f"[tool:{tool}] {brief}" if brief else f"[tool:{tool}]"

    # Side-effect tools: retain input + truncated output (errors kept up to cap)
    line = f"[tool:{tool}] {brief}".rstrip()
    out = state.get("output")
    err = state.get("error")
    if status == "error" or err:
        err_text = str(err or out or "")[:MAX_TOOL_OUTPUT]
        line += f" -> error: {err_text}"
    elif isinstance(out, str) and out.strip():
        line += f" -> {out.strip()[:MAX_TOOL_OUTPUT]}"
    return line


def clip_transcript(export_data: dict) -> str:
    """Clip export.json ({info, messages}) into extraction transcript text

    user/assistant text retained (overlong single segments truncated); reasoning discarded;
    tool parts generate event markers via _clip_tool_part.
    """
    lines: list[str] = []
    for msg in export_data.get("messages", []):
        role = (msg.get("info") or {}).get("role", "?")
        for part in msg.get("parts", []):
            ptype = part.get("type")
            if ptype == "text":
                text = (part.get("text") or "").strip()
                if text:
                    lines.append(f"{role}: {text[:MAX_TEXT_PART]}")
            elif ptype == "tool":
                marker = _clip_tool_part(part)
                if marker:
                    lines.append(marker)
            # reasoning/step-start/step-finish etc. ignored
    transcript = "\n".join(lines)
    return transcript


def split_transcript(transcript: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split transcript into chunks at line boundaries with overlap context

    Split points at line starts (each line is a complete message/tool marker, guaranteed by clip_transcript).
    Returns [chunk_text, ...]; single-element list if transcript doesn't exceed chunk_size.
    """
    if len(transcript) <= chunk_size:
        return [transcript]
    lines = transcript.split("\n")
    chunks: list[str] = []
    i = 0
    while i < len(lines):
        # Non-first chunk: prepend overlap chars from previous chunk tail (context at chunk head)
        header = ""
        if chunks:
            header_lines: list[str] = []
            remaining = overlap
            j = i - 1
            while j >= 0 and remaining > 0:
                header_lines.insert(0, lines[j])
                remaining -= len(lines[j]) + 1
                j -= 1
            header = "\n".join(header_lines) + "\n" if header_lines else ""
        chunk_lines: list[str] = []
        body_size = 0
        while i < len(lines) and body_size + len(lines[i]) + 1 <= chunk_size:
            chunk_lines.append(lines[i])
            body_size += len(lines[i]) + 1  # +1 for \n
            i += 1
        if not chunk_lines:
            # Single line exceeds chunk_size: force include (prevent infinite loop)
            chunk_lines.append(lines[i])
            i += 1
        chunks.append(header + "\n".join(chunk_lines))
    if len(chunks) > MAX_CHUNKS:
        # Degradation: chunk count exceeds safety cap → keep head and tail, return first MAX_CHUNKS chunks
        half = MAX_CHUNKS // 2
        return chunks[:half] + [f"...[{len(chunks) - MAX_CHUNKS} chunks omitted]..."] + chunks[-half:]
    return chunks


def deduplicate_episodes(episodes: list[dict]) -> list[dict]:
    """Deduplicate and merge multi-chunk extraction results by normalized goal text

    - Normalized goal exactly equal → same event: keep the one with longest outcome
    - Outcome conflict (one success, one failure) → keep both (different attempts)
    - Drop entries with empty goal
    """
    if len(episodes) <= 1:
        return [e for e in episodes if e.get("goal")]
    # Pass 1: group by normalized goal
    groups: dict[str, list[dict]] = {}
    for ep in episodes:
        g = ep.get("goal")
        if not g:
            continue
        key = _goal_norm(g)
        groups.setdefault(key, []).append(ep)
    # Pass 2: merge within same key
    result: list[dict] = []
    for eps in groups.values():
        if len(eps) == 1:
            result.append(eps[0])
            continue
        # Check for outcome conflict (one success, one failure)
        has_success = any("Success" in e.get("outcome", "") for e in eps)
        has_failure = any(("Failure" in e.get("outcome", "") or "Error" in e.get("outcome", "")) for e in eps)
        if has_success and has_failure:
            # Conflict: keep both, success first
            result.extend(sorted(eps, key=lambda e: 0 if "Success" in e.get("outcome", "") else 1))
        else:
            # Non-conflict: keep the one with longest outcome
            best = max(eps, key=lambda e: len(e.get("outcome", "")))
            result.append(best)
    return result


def build_prompt(transcript: str) -> str:
    return EXTRACT_PROMPT.format(transcript=transcript)


def _extract_json_array(text: str) -> "list | None":
    """Fault-tolerant JSON array extraction from LLM output (strip markdown fence, extract first [...])

    Rescue path: when output is truncated by max_tokens (array unclosed), cut to last complete
    object and append `]` — truncation only loses trailing incomplete events, complete events preserved (confirmed on long sessions).
    """
    text = text.strip()
    # Strip ```json ... ``` fence (compatible with json followed by attributes like title=events)
    m = re.search(r"```(?:json[^\n]*)?\s*\n?(\[[\s\S]*?\])\s*```", text)
    candidate = m.group(1) if m else None
    if candidate is None:
        start, end = text.find("["), text.rfind("]")
        if start == -1:
            return None
        candidate = text[start : end + 1] if end > start else text[start:]
    try:
        data = json.loads(candidate)
        return data if isinstance(data, list) else None
    except json.JSONDecodeError:
        pass
    # Rescue: cut to last complete object boundary ("},{", or "}"), append ] to close
    for boundary in ("},", "}"):
        last_obj = candidate.rfind(boundary)
        if last_obj == -1:
            continue
        try:
            data = json.loads(candidate[: last_obj + len(boundary)] + "]")
            return data if isinstance(data, list) else None
        except json.JSONDecodeError:
            pass
    return None


def parse_episodes(llm_output: str) -> "tuple[list[dict], str | None]":
    """Parse and validate LLM extraction output

    Returns (episodes, error). Each episode is guaranteed to have non-empty goal/outcome,
    lesson kept only if non-empty string; events without goal discarded by design (not counted as error).
    error non-empty means parse failure (caller may retry/degrade).
    """
    data = _extract_json_array(llm_output)
    if data is None:
        return [], f"JSON parse failed: first 120 chars={llm_output[:120]!r}"
    episodes = []
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            continue
        goal = str(item.get("goal") or "").strip()
        outcome = str(item.get("outcome") or "").strip()
        if not goal or not outcome:
            continue  # Required fields missing: discard this event (design: better none than wrong)
        ep = {"goal": goal[:500], "outcome": outcome[:1000]}
        lesson = str(item.get("lesson") or "").strip()
        if lesson:
            ep["lesson"] = lesson[:500]
        episodes.append(ep)
    return episodes, None


def compose_memory_text(ep: dict, scene: str, date: str) -> str:
    """Episode storage text: lesson-first compact narrative (retrieval surface + injection body)"""
    parts = [f"[Episode] {ep['goal']}", f"Result: {ep['outcome']}"]
    if ep.get("lesson"):
        parts.append(f"Lesson: {ep['lesson']}")
    parts.append(f"({scene}, {date})")
    return "\n".join(parts)
