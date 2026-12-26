"""Codex rollout JSONL read-side normalization (server package).

Rollout files are stored VERBATIM on S3 (sync filesystem target); this module converts
them at read time into the shapes consumers expect (per docs/en/developer/codex-support.md
§7.5: native storage, read-side normalization):

- read_rollout_meta: cheap session_meta extraction (sync cursor, upload validation)
- rollout_to_export: synthesis of opencode export.json shape for consolidation
  (clip_transcript), preserving tool-call evidence as tool parts (episode fidelity)
- rollout_session_summary: lightweight fields for session list display

Envelope format (verified against codex 0.170.0 real files):
{"timestamp": ISO8601, "ordinal": N, "type": "session_meta"|"response_item"|..., "payload": {...}}
Message items are detected STRUCTURALLY (payload has role + content list) — immune to
type-string spelling across codex versions.
"""

import json
import re
from datetime import datetime

# Codex injects <environment_context>...</environment_context> scaffolding into user turns
# (cwd/shell/date — codex-internal, not user content); strip so titles and memory/episode
# extraction see the real prompt (first user message is often ONLY this block).
ENV_CTX_RE = re.compile(r"<environment_context>.*?</environment_context>\s*", re.DOTALL)

KEEP_ROLES = {"user", "assistant"}
_TEXT_TYPES = {"input_text", "output_text"}

# Codex prepends the project's AGENTS.md as the first user-role message
# ("# AGENTS.md instructions\n\n<INSTRUCTIONS>…</INSTRUCTIONS>"). It is static
# file content, not conversation: keeping it would anchor session titles to
# junk ("# AGENTS.md instructions" in session list) and pollute transcripts.
_AGENTS_MD_ENVELOPE_RE = re.compile(r"^\s*#\s*AGENTS\.md instructions\b", re.IGNORECASE)


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def _iter_envelopes(data: bytes):
    for line in data.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue  # corrupt line (partial write) — skip, never abort


def read_rollout_meta(data: bytes) -> dict | None:
    """Cheap extraction for sync: session_id/cwd/source/timestamps/line count."""
    meta = None
    first_ts = last_ts = None
    lines = 0
    for env in _iter_envelopes(data):
        lines += 1
        ts = env.get("timestamp")
        if ts:
            if first_ts is None:
                first_ts = ts
            last_ts = ts
        if env.get("type") == "session_meta":
            payload = env.get("payload") or {}
            if meta is None:
                meta = payload
    if not meta or not meta.get("session_id"):
        return None
    return {
        "session_id": meta["session_id"],
        "cwd": meta.get("cwd") or "",
        "source": meta.get("source") or "",
        "created": _parse_iso(meta.get("timestamp")) or _parse_iso(first_ts),
        "updated": _parse_iso(last_ts),
        "lines": lines,
    }


def _message_text(payload: dict) -> str:
    content = payload.get("content")
    if not isinstance(content, list):
        return ""
    texts = [
        c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") in _TEXT_TYPES and c.get("text")
    ]
    return ENV_CTX_RE.sub("", "\n".join(t for t in texts if t)).strip()


def rollout_to_export(data: bytes) -> dict | None:
    """Synthesize opencode export.json shape ({info, messages}) from a rollout file.

    - info: id/directory/time/source_agent from session_meta
    - messages: user/assistant text parts (env-context stripped);
      function_call/-output become tool parts so clip_transcript emits tool markers
      (episode fidelity: tool evidence preserved, matching opencode exports);
      reasoning/turn_context/token_usage/event_msg/world_state skipped
    """
    meta = None
    messages: list[dict] = []
    last_ts = None
    for env in _iter_envelopes(data):
        ts = env.get("timestamp")
        if ts:
            last_ts = ts
        payload = env.get("payload") or {}
        if env.get("type") == "session_meta":
            if meta is None:
                meta = payload
            continue
        role = payload.get("role")
        if role and isinstance(payload.get("content"), list):
            if role not in KEEP_ROLES:
                continue
            text = _message_text(payload)
            if text:
                if role == "user" and _AGENTS_MD_ENVELOPE_RE.match(text):
                    continue  # static AGENTS.md injection, not a conversation message
                messages.append({"info": {"role": role}, "parts": [{"type": "text", "text": text}]})
            continue
        ptype = payload.get("type")
        if ptype == "function_call":
            messages.append(
                {
                    "info": {"role": "assistant"},
                    "parts": [
                        {
                            "type": "tool",
                            "tool": payload.get("name") or "tool",
                            "state": {"input": payload.get("arguments"), "output": None},
                        }
                    ],
                }
            )
        elif ptype == "function_call_output":
            # Attach output to the most recent tool part when possible
            for prev in reversed(messages):
                for part in prev.get("parts", []):
                    if part.get("type") == "tool":
                        part.setdefault("state", {})["output"] = payload.get("output")
                        break
                else:
                    continue
                break

    if not meta or not meta.get("session_id"):
        return None
    created = _parse_iso(meta.get("timestamp"))
    updated = _parse_iso(last_ts)
    info = {
        "id": meta["session_id"],
        "directory": meta.get("cwd") or "",
        "source_agent": "codex",
        "time": {
            "created": int(created * 1000) if created else None,
            "updated": int(updated * 1000) if updated else None,
        },
    }
    return {"info": info, "messages": messages}


# ---------------------------------------------------------------------------
# Restore helpers (file-placement restore: remap cwd + target path)
# ---------------------------------------------------------------------------


def remap_rollout_cwd(data: bytes, workdir: str) -> bytes:
    """Rewrite cwd fields to the local workdir for cross-device restore.

    Rewrites session_meta.cwd and turn_context cwd; every other field/line is
    byte-preserved (envelopes re-serialized with ensure_ascii=False; corrupt lines
    passed through unchanged).
    """
    out: list[str] = []
    for line in data.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            env = json.loads(stripped)
        except json.JSONDecodeError:
            out.append(stripped)
            continue
        payload = env.get("payload")
        if isinstance(payload, dict):
            if env.get("type") in ("session_meta", "turn_context") and payload.get("cwd"):
                payload["cwd"] = workdir
        out.append(json.dumps(env, ensure_ascii=False))
    return ("\n".join(out) + "\n").encode()


def rollout_target_path(codex_home: str, sid: str, data: bytes) -> str:
    """Compute the restore target path: {codex_home}/sessions/YYYY/MM/DD/rollout-<ts>-<sid>.jsonl

    Date shard + filename timestamp reconstructed from session_meta.timestamp converted
    to LOCAL time (codex names rollout files in local time); falls back to first envelope
    timestamp, then now. Codex's resume picker scans recursively, so shard drift is harmless.
    """
    meta = None
    first_ts = None
    for env in _iter_envelopes(data):
        if first_ts is None and env.get("timestamp"):
            first_ts = env["timestamp"]
        if env.get("type") == "session_meta":
            meta = env.get("payload") or {}
            break
    ts = _parse_iso((meta or {}).get("timestamp")) or _parse_iso(first_ts)
    from pathlib import Path

    dt = datetime.fromtimestamp(ts) if ts else datetime.now()
    stamp = dt.strftime("%Y-%m-%dT%H-%M-%S")
    shard = dt.strftime("%Y/%m/%d")
    return str(Path(codex_home) / "sessions" / shard / f"rollout-{stamp}-{sid}.jsonl")


def rollout_line_count(data: bytes) -> int:
    """Number of envelope lines (for local-newer protection on restore)."""
    return sum(1 for _ in _iter_envelopes(data))


def rollout_session_summary(data: bytes) -> dict | None:
    export = rollout_to_export(data)
    if not export:
        return None
    info = export["info"]
    title = ""
    count = 0
    for msg in export["messages"]:
        if msg["info"]["role"] in KEEP_ROLES:
            count += sum(1 for p in msg["parts"] if p.get("type") == "text" and p.get("text"))
            if not title and msg["info"]["role"] == "user":
                title = next((p["text"] for p in msg["parts"] if p.get("type") == "text"), "")
    created = info["time"].get("created")
    updated = info["time"].get("updated")
    return {
        "title": title,
        "created_at": created / 1000 if created else None,
        "updated_at": updated / 1000 if updated else None,
        "agent": "codex",
        "message_count": count,
        "directory": info["directory"],
    }
