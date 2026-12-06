"""OpenHands trajectory → OpenCode export.json form adapter

Mapping (input contract for clip_transcript):
- instruction → user text
- agent action events (run/run_ipython, args.thought+args.command)
  → assistant message: thought as text part + bash tool part (input.command)
- observation events (cause links to action id, content is command output)
  → merged into corresponding bash tool part's state.output (exit code≠0 → status=error)
- agent/user message events → corresponding role text
- finish → assistant text

OpenHands event format (observed from output.jsonl):
  action event:  {source: agent, action: run|run_ipython|message|finish,
                  args: {command, thought, ...}, message, ...}
  observation:   {source: agent, observation: run, cause: <action_id>,
                  content: "<command output>", message: "... exit code N"}
"""

from __future__ import annotations


def to_opencode_export(item: dict) -> dict:
    """One subset record → OpenCode export.json form {info, messages}"""
    iid = item["instance_id"]
    ts = None
    for e in item["history"]:
        if e.get("timestamp"):
            ts = e["timestamp"]
            break

    messages: list[dict] = []

    def text_msg(role: str, text: str):
        if text and text.strip():
            messages.append({"info": {"role": role}, "parts": [{"type": "text", "text": text.strip()}]})

    text_msg("user", item.get("instruction", ""))

    pending_tool: dict | None = None  # current bash tool part awaiting observation
    for e in item["history"]:
        action = e.get("action")
        if action in ("run", "run_ipython"):
            args = e.get("args") or {}
            parts = []
            thought = (args.get("thought") or "").strip()
            if thought:
                parts.append({"type": "text", "text": thought})
            tool_part = {
                "type": "tool",
                "tool": "bash",
                "state": {"status": "completed", "input": {"command": args.get("command", "")}, "output": ""},
            }
            parts.append(tool_part)
            messages.append({"info": {"role": "assistant"}, "parts": parts})
            pending_tool = tool_part
        elif e.get("observation") is not None and pending_tool is not None:
            content = str(e.get("content") or "")
            pending_tool["state"]["output"] = content[:4000]
            if "exit code 0" not in str(e.get("message", "")):
                pending_tool["state"]["status"] = "error"
            pending_tool = None
        elif action == "message" or (e.get("source") == "agent" and not action):
            text_msg("assistant", e.get("message", ""))
        elif e.get("source") == "user" and action is None:
            text_msg("user", e.get("message", ""))
        elif action == "finish":
            text_msg("assistant", f"Task finished. {e.get('message', '')}")
            pending_tool = None

    return {
        "info": {"id": f"swe-{iid}", "directory": f"/swe/{iid}", "time": {"created": ts, "updated": ts}},
        "messages": messages,
    }
