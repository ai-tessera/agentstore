"""AgentStore task checkpoint extraction: in-progress session → resumable task card (p7-s2 / Task memory layer)

Design decisions:
- Task = checkpoint snapshot of in-progress session (episode = post-hoc experience of completed session, complementary)
- Source data fully available: sync already captured todo.json + export.json (zero new collection)
- Schema: goal/current_step extracted by LLM from transcript tail; pending_steps read deterministically from todo.json
  (no LLM needed); blocker optional (only with evidence); scene/occurred_at/refs deterministic
- Zero-information sessions produce nothing (no uncompleted todos → skip; LLM can't extract goal → discard)
"""

import logging

from .episode import _extract_json_array

logger = logging.getLogger(__name__)

# Task extraction prompt version: increment on upgrade, consolidation state uses this to trigger re-extraction
TASK_PROMPT_VERSION = "tk1"

TASK_PROMPT = """You are a task checkpoint extractor. A coding session was interrupted, below are its uncompleted todos and session tail transcript.
Extract a "checkpoint resume card" so anyone (or Agent) can continue from it.

Output three fields:
- goal (required): what this task is trying to do, one sentence
- current_step (required): current progress — what's done, what's blocked, one sentence
- blocker (optional): current blocking point (error/waiting for confirmation/missing info). Do not write without a clear blocker, no fabrication

Output only a JSON array, nothing else:
[{{"goal": "...", "current_step": "...", "blocker": "..."}}]

Uncompleted todos:
{todos}

Session tail transcript:
{transcript}"""

MAX_TAIL_CHARS = 12_000  # tail transcript truncation (checkpoint only needs tail context)


def pending_todos(todo_data: list) -> list[str]:
    """Extract uncompleted item text from todo.json (status not completed/done/cancelled), deterministic, no LLM"""
    pending = []
    for item in todo_data or []:
        status = str(item.get("status", "")).lower()
        if status in ("completed", "done", "cancelled"):
            continue
        content = str(item.get("content") or "").strip()
        if content:
            pending.append(content)
    return pending


def transcript_tail(export_data: dict, limit: int = MAX_TAIL_CHARS) -> str:
    """Session tail plain text (user/assistant text parts, tool output excluded — checkpoint reads conversation flow)"""
    lines = []
    for msg in export_data.get("messages", []):
        role = (msg.get("info") or {}).get("role", "?")
        for part in msg.get("parts", []):
            if part.get("type") == "text":
                text = (part.get("text") or "").strip()
                if text:
                    lines.append(f"{role}: {text[:800]}")
    tail = "\n".join(lines)
    return tail[-limit:] if len(tail) > limit else tail


def build_task_prompt(todos: list[str], tail: str) -> str:
    return TASK_PROMPT.format(todos="\n".join(f"- {t}" for t in todos), transcript=tail or "(none)")


def parse_task(llm_output: str) -> "tuple[dict | None, str | None]":
    """Parse and validate checkpoint extraction output (reuses episode's JSON fault-tolerance/truncation rescue)"""
    data = _extract_json_array(llm_output)
    if not data:
        return None, f"JSON parse failed: first 120 chars={llm_output[:120]!r}"
    item = data[0]
    if not isinstance(item, dict):
        return None, "Output is not an object"
    goal = str(item.get("goal") or "").strip()
    current = str(item.get("current_step") or "").strip()
    if not goal or not current:
        return None, "Required fields missing (goal/current_step)"
    task = {"goal": goal[:300], "current_step": current[:500]}
    blocker = str(item.get("blocker") or "").strip()
    if blocker:
        task["blocker"] = blocker[:300]
    return task, None


def compose_task_text(task: dict, pending: list[str], scene: str, date: str) -> str:
    """Task card storage text (retrieval surface + injection body)"""
    parts = [f"[Task] {task['goal']}", f"Progress: {task['current_step']}"]
    if pending:
        parts.append("Pending: " + "; ".join(p[:80] for p in pending[:5]))
    if task.get("blocker"):
        parts.append(f"Blocker: {task['blocker']}")
    parts.append(f"({scene}, {date})")
    return "\n".join(parts)
