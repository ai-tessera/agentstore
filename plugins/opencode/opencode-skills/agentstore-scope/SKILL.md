---
name: agentstore-scope
description: Views or changes the default memory scope (project, session, or global) used when saving and searching memories. Use when the user wants to control whether memories are scoped to this repo, this run, or shared across all their projects.
---

# AgentStore Scope

View or change the **default memory scope** — the scope the memory tools use when
no explicit `scope` is given. The setting persists in `~/.agentstore/config.yaml`
under `plugins.agentstore.default_scope` (with optional `plugins.agentstore.opencode`
/ `plugins.agentstore.zl` host overrides), and the plugin reads the effective value
fresh on each memory operation, so a change takes effect immediately in the current
session. `~/.agentstore/.mem0/settings.json` and legacy `~/.mem0/settings.json`
still provide per-key fallback when the config key is absent.

The three scopes:

- `project` (default) — this repo only. Filters by `user_id` + `app_id`.
- `session` — this run only. Adds `run_id` (the current session) so memories are
  isolated to this conversation.
- `global` — across ALL your projects. Filters by `user_id` only; writes drop
  `app_id` so the memory is user-wide.

## Execution

### Step 1: Determine intent

Look at the user's message for a target scope word: `project`, `session`, or
`global` (also accept "repo"→project, "run"→session, "all"/"everywhere"→global).

- No target word present → **View mode** (Step 2).
- A target word present → **Change mode** (Step 3).

### Step 2: View mode — show the current scope

1. Resolve the current default scope in precedence order:

   - `plugins.agentstore.<host>.default_scope` in `$HOME/.agentstore/config.yaml` (or `$AGENTSTORE_CONFIG`), where `<host>` is `opencode` or `zl` if that override block sets the key;
   - otherwise shared `plugins.agentstore.default_scope`;
   - otherwise `default_scope` in `$HOME/.agentstore/.mem0/settings.json`, then legacy `$HOME/.mem0/settings.json` (or `$AGENTSTORE_SETTINGS`);
   - otherwise `project` (the default).

   Extract only the plugin section so credentials in `storage`/`llm`/`embedder` never enter context:

   ```bash
   _CFG="${AGENTSTORE_CONFIG:-$HOME/.agentstore/config.yaml}"
   [ -f "$_CFG" ] && awk '
     /^plugins:[[:space:]]*(#.*)?$/ { in_plugins=1; next }
     in_plugins && /^[^[:space:]#]/ { in_plugins=0 }
     in_plugins { print }
   ' "$_CFG"
   _JSON="${AGENTSTORE_SETTINGS:-$HOME/.agentstore/.mem0/settings.json}"
   [ -f "$_JSON" ] && grep -oE '"(default_scope|global_search)"[[:space:]]*:[[:space:]]*("[^"]*"|true|false)' "$_JSON" || true
   _LEGACY="$HOME/.mem0/settings.json"
   [ -z "${AGENTSTORE_SETTINGS:-}" ] && [ -f "$_LEGACY" ] && grep -oE '"(default_scope|global_search)"[[:space:]]*:[[:space:]]*("[^"]*"|true|false)' "$_LEGACY" || true
   ```

   If the override blocks disagree, report the current host's effective value and mention the other override. Treat a missing or invalid file as having no keys.

2. (Optional) Show how many memories live in the current scope by calling
   `get_memories` with `scope="<current>"`, `page_size=1`, and reading the
   `count` (or result length) from the response.

3. Display using the identity the plugin exported (do NOT re-shell git):

   ```
   AgentStore memory scope

   Current default scope: <current>

     project  - this repo only (user + app_id)        <marker if active>
     session  - this run only (adds run_id)           <marker if active>
     global   - all your projects (user-wide)          <marker if active>

   User:    ${MEM0_USER_ID}
   Project: ${MEM0_APP_ID}
   Session: ${MEM0_SESSION_ID}

   To change: /agentstore-scope session    (or project / global)
   ```

   Put `[active]` next to the current scope. If you fetched a count in step 2,
   add a `Memories in scope: <N>` line.

### Step 3: Change mode — set a new scope

1. Validate the target is one of `project`, `session`, `global`. If not, show the
   three options and stop.

2. Edit only the plugin block without reading the whole config (it contains
   credentials). Set `plugins.agentstore.default_scope` to the target. If either
   `plugins.agentstore.opencode.default_scope` or
   `plugins.agentstore.zl.default_scope` already exists, update it to the same
   target as well — otherwise that override would keep winning. If the file or
   block is missing, add it. This script preserves every other line and comment:

   ```bash
   # Replace "global" with the validated target.
   TARGET="global" python3 - <<'PY'
   import os, re
   from pathlib import Path

   target = os.environ["TARGET"]
   p = Path(os.environ.get("AGENTSTORE_CONFIG") or Path.home() / ".agentstore" / "config.yaml")
   lines = p.read_text().splitlines() if p.exists() else []

   def content(line):
       s = line.strip()
       return bool(s) and not s.startswith("#")

   def indent(line):
       return len(line) - len(line.lstrip(" "))

   def end_of(start, parent):
       i = start + 1
       while i < len(lines) and not (content(lines[i]) and indent(lines[i]) <= parent):
           i += 1
       return i

   pidx = next((i for i, l in enumerate(lines) if re.match(r"^plugins:\s*(#.*)?$", l)), None)
   if pidx is None:
       if lines and lines[-1].strip():
           lines.append("")
       lines += ["plugins:", "  agentstore:", f"    default_scope: {target}"]
   else:
       aidx = next((i for i in range(pidx + 1, end_of(pidx, 0))
                    if re.match(r"^  agentstore:\s*(#.*)?$", lines[i])), None)
       if aidx is None:
           lines[pidx + 1:pidx + 1] = ["  agentstore:", f"    default_scope: {target}"]
       else:
           found = False
           for i in range(aidx + 1, end_of(aidx, 2)):
               m = re.match(r"^(    default_scope:\s*)([^#]*?)(\s*#.*)?$", lines[i])
               if m:
                   lines[i] = m.group(1) + target + (m.group(3) or "")
                   found = True
           if not found:
               lines.insert(aidx + 1, f"    default_scope: {target}")
           for i in range(aidx + 1, len(lines)):
               if content(lines[i]) and indent(lines[i]) <= 2:
                   break
               if re.match(r"^    (opencode|zl):\s*(#.*)?$", lines[i]):
                   for j in range(i + 1, end_of(i, 4)):
                       m = re.match(r"^(      default_scope:\s*)([^#]*?)(\s*#.*)?$", lines[j])
                       if m:
                           lines[j] = m.group(1) + target + (m.group(3) or "")
   p.parent.mkdir(parents=True, exist_ok=True)
   p.write_text("\n".join(lines) + ("\n" if lines else ""))
   PY
   ```

   Do not rewrite the whole config file from JSON or drop fields such as
   `global_search`, `capture_every`, or unrelated sections. Leave the JSON
   settings files untouched; the YAML value takes precedence.

3. Confirm:

   ```
   Default memory scope changed: <old> -> <new>

   <one line describing the effect — see below>
   Applies immediately to memory tools in this session.

   To revert: /agentstore-scope <old>
   ```

   Effect lines:
   - project → "New memories and searches are limited to this repo."
   - session → "New memories and searches are limited to this run (this conversation)."
   - global → "New memories and searches span all your projects. delete_all_memories still needs an explicit scope=global to delete user-wide."

### Notes

- This only changes the **default**. Any memory tool call can still pass an
  explicit `scope` to override it for that one call.
- Effective precedence is host override > shared `plugins.agentstore` >
  `~/.agentstore/.mem0/settings.json` > legacy `~/.mem0/settings.json` >
  built-in default (`project`).
- `delete_all_memories` deliberately ignores the default scope: deleting
  user-wide always requires an explicit `scope="global"`, so changing the
  default can never turn a routine cleanup into a cross-project wipe.
- `global` scope (this user, all their projects) is distinct from the separate
  `global_search` setting (all users). Leave `global_search` untouched here.

## Output formatting

IMPORTANT: Do NOT use markdown in your output. OpenCode TUI renders text verbatim — markdown like **bold**, ## headers, and | table | syntax appears as raw characters. Use plain text with indentation for structure. Use dashes for lists. Use spaces to align columns instead of markdown tables.
