# @agentstore/opencode-plugin

Persistent memory for [OpenCode](https://opencode.ai). Your agent remembers decisions, preferences, and learnings across sessions automatically.

Current package version: `0.3.0`. This native TypeScript integration keeps its own tools and scopes while sharing redaction and lifecycle utilities with [agent-plugin-core](../agent-plugin-core/README.md).

Sidekick is available only in the [Claude Code plugin](../claude-code-plugin/README.md#sonnet-sidekick-agent).

## Install

```bash
opencode plugin @agentstore/opencode-plugin
```

This adds the plugin to your `~/.config/opencode/opencode.json`. The plugin registers its memory tools and skills. No MCP server configuration is needed.

**Or let your agent do it**: paste this into OpenCode:

```
Install @agentstore/opencode-plugin by following https://raw.githubusercontent.com/agentstoreai/agentstore/main/integrations/opencode-plugin/README.md
```

Get your API key (free): [app.agentstore.ai/dashboard/api-keys](https://app.agentstore.ai/dashboard/api-keys)

```bash
echo 'export MEM0_API_KEY="m0-your-key"' >> ~/.zshrc && source ~/.zshrc
```

Restart OpenCode.

## What's included

| Component                  | Description                                                                                                                                                                                                   |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **10 Native Memory Tools** | `add_memory`, `search_memories`, `get_memories`, `update_memory`, `delete_memory`, and more, backed by the `agentstoreai` SDK                                                                                 |
| **Lifecycle Hooks**        | Auto-search on session start and every prompt, error memory lookup, compaction context, secret redaction                                                                                                      |
| **7 Skills**               | `/agentstore-remember`, `/agentstore-tour`, `/agentstore-search`, `/agentstore-status`, `/agentstore-scope`, `/agentstore-forget`, `/agentstore-context-loader`. Discovered through OpenCode's `skills.paths` |

## Hooks

Written in TypeScript. Memory operations are native OpenCode tools backed by the [agentstoreai](https://www.npmjs.com/package/agentstoreai) SDK directly.

| Hook                   | Event                                  | What it does                                                                                                                                                                                |
| ---------------------- | -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Config**             | `config`                               | Registers the `/agentstore-*` slash commands (via `config.command`) and adds the plugin's own `opencode-skills/` dir to OpenCode's `skills.paths` for skill discovery without copying files |
| **Session idle**       | `event` (`session.idle`)               | Flushes residual short-session capture buffers so the last messages are not lost                                                                                                            |
| **Chat message**       | `chat.message`                         | Loads prior memories on session start, searches relevant memories before each prompt, auto-captures learnings periodically                                                                  |
| **Pre-tool**           | `tool.execute.before`                  | Blocks MEMORY.md writes, steering them to the `add_memory` tool                                                                                                                             |
| **Post-tool**          | `tool.execute.after`                   | Scans bash errors and pre-fetches related memories                                                                                                                                          |
| **Messages transform** | `experimental.chat.messages.transform` | Injects memory context (session memories, search results, error lookups) into the prompt                                                                                                    |
| **Compaction**         | `experimental.session.compacting`      | Stores session state memory, then injects prior memories into compaction context                                                                                                            |
| **Shell env**          | `shell.env`                            | Exports `MEM0_USER_ID`, `MEM0_APP_ID`, `MEM0_SESSION_ID`, and `MEM0_BRANCH` to shell                                                                                                        |

## Memory Tools

| Tool                  | Description                                                 |
| --------------------- | ----------------------------------------------------------- |
| `add_memory`          | Save text or conversation history                           |
| `search_memories`     | Semantic search across memories                             |
| `get_memories`        | List memories with filters and pagination                   |
| `get_memory`          | Retrieve a specific memory by ID                            |
| `update_memory`       | Overwrite a memory's text by ID                             |
| `delete_memory`       | Delete a single memory by ID                                |
| `delete_all_memories` | Bulk delete all memories in scope                           |
| `delete_entities`     | Delete an entity and its memories                           |
| `list_entities`       | List users/agents/apps stored in AgentStore                 |
| `get_event_status`    | Check the processing status of an asynchronous memory event |

## Memory scope

`add_memory`, `search_memories`, `get_memories`, and `delete_all_memories` accept an optional `scope`. You can set the **default**
scope (used when none is passed) with the `/agentstore-scope` skill:

| Scope               | Reads                                        | Writes                     |
| ------------------- | -------------------------------------------- | -------------------------- |
| `project` (default) | this repo (`user_id` + `app_id`)             | this repo                  |
| `session`           | this run (adds `run_id`)                     | this run                   |
| `global`            | all your projects (filtered by your user ID) | user-wide (drops `app_id`) |

```
/agentstore-scope            # show the current default scope
/agentstore-scope global     # save & search across all your projects by default
/agentstore-scope project    # back to repo-only (default)
```

The default persists in `~/.agentstore/config.yaml` under `plugins.agentstore.default_scope`
and is read fresh on each memory operation, so changes apply without a restart.
`~/.agentstore/.mem0/settings.json`, then legacy `~/.mem0/settings.json`, provide
per-key fallback, and `plugins.agentstore.opencode` / `plugins.agentstore.zl`
override the shared value for a single host. See [the configuration reference](../../docs/zh/user/conf.md)
(Chinese) or [English](../../docs/en/user/conf.md).
`delete_all_memories` always requires an explicit `scope="global"` to delete
user-wide, so changing the default can't trigger a cross-project wipe.

## Artifact auto-capture

On completion of write/edit tools, the plugin records an `artifact_event` memory for files inside the current project and auto-archives out-of-project documents/images (`.md`, `.docx`, `.pdf`, `.pptx`, `.png`, etc.) as artifacts, with a 60-second per-path debounce. Files inside another Git repository are skipped so editing a sibling repository from the current session does not create unexpected artifact copies.

Configuration (restart OpenCode/zl after changing):

- `~/.agentstore/config.yaml` -> `plugins.agentstore`: `artifact_capture: false` disables auto-capture (the explicit `save_artifact` tool still works); `artifact_ignore_paths: ["/tmp/opencode", "~/scratch"]` skips matching paths; `artifact_extensions: [...]` overrides the extension list.
- Plugin options: `artifactCapture: false` also disables auto-capture (an option cannot re-enable it when config sets `artifact_capture: false`); `artifactIgnorePaths: [...]` adds more ignored paths (unioned with the config list); `artifactExtensions: [...]` overrides the config extension list.
- `~/.agentstore/.mem0/settings.json` and legacy `~/.mem0/settings.json` still work as per-key fallbacks; `plugins.agentstore.opencode` / `.zl` override shared values per host.
- Ignore paths use path-boundary prefix matching, expand `~`, and resolve relative paths against the launch/session directory.

## Capture and session context

Automatic capture saves every tenth qualifying user prompt by default (`plugins.agentstore.capture_every`). Other exchanges and assistant conclusions can be saved through `add_memory` or the remember skill; this is not a complete transcript recorder. Captured text is truncated at 4,000 characters per message before inference (a single pasted log would otherwise burn tens of thousands of LLM tokens in one batch); explicit `add_memory`/remember saves are not truncated.

Automatic capture uses the user and repository IDs, with the session ID in metadata. Explicit `session`-scope writes and searches use the top-level `run_id` filter. A session-scoped search therefore does not automatically include project memories that only carry `metadata.session_id`.

Automatic compaction and recall are throttled per session to prevent loops from multiplying LLM/S3 cost: `compaction_min_interval_seconds` (default 1800, `0` disables) limits pre-compaction `session_state` summary writes and compaction-time recall searches, and identical summaries are deduplicated; `auto_recall_min_interval_seconds` (default 60, `0` disables) limits automatic prompt, resume, and bash-error recall searches. Explicit `add_memory` / `search_memories` tools are never throttled by these gates. Both settings are read fresh from `plugins.agentstore` in `~/.agentstore/config.yaml` (with `~/.agentstore/.mem0/settings.json` and legacy `~/.mem0/settings.json` fallback).

These `project`/`session`/`global` scopes are specific to this integration, not the Python plugins' `repo`/`dir`/`mine` scopes. An explicit `scope="global"` works per call when the user asks for cross-project memory; use `/agentstore-scope global` to make it the default.

## Verify

Start OpenCode and ask: _"Search my memories for recent decisions"_

If the `agentstore` tools respond, you're all set.

## Troubleshooting

| Problem            | Fix                                                                 |
| ------------------ | ------------------------------------------------------------------- |
| No tools appearing | Restart OpenCode after installing                                   |
| 401 Unauthorized   | Check that `MEM0_API_KEY` is set to a valid key without printing it |
| Plugin not loading | Run `opencode plugin @agentstore/opencode-plugin` again             |

## License

Apache-2.0
