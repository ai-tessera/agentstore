# Codex Support (conclusions)

> Integration points and final conclusions, confirmed by reading the codex source
> (codex-rs). The implementation is fully landed.

## 0. Core conclusion: codex already has a native memory system

`codex-rs/memories/` (a read crate + a write crate) plus `core/src/context/memory.rs`
implement a memory pipeline structurally similar to agentstore's:

| Component | codex native                                                                                    | agentstore counterpart                  |
| --------- | ----------------------------------------------------------------------------------------------- | --------------------------------------- |
| Phase 1   | rollout extraction (per-session LLM -> raw_memory/summary -> state DB)                          | `_consolidate_one` (session -> episode) |
| Phase 2   | global consolidation (merge into `~/.codex/memories/` file artifacts + consolidation sub-agent) | `_rules_pass` (episode -> rule)         |
| Read path | injects a developer-role `memories.instructions` fragment (<=10k tokens, truncated at 8.9KB)    | plugin first-message memory block       |
| Storage   | state DB (SQLite) + `~/.codex/memories/` (raw_memories.md, rollout_summaries/, git baseline)    | S3 bucket + vector store                |

**Key difference**: codex native memory is **purely local** - no cloud sync, no cross-device,
no object storage, no vector semantic retrieval (it picks Top-N files by
usage_count/recency, not embedding recall). The agentstore value proposition (cloud memory
foundation + cross-device + semantic retrieval) holds.

**Conclusion**: the same mutually-exclusive situation as kmem - `setup --agent codex`
disables native memory (original values backed up in the manifest, restored by uninstall):

```toml
[memories]
generate_memories = false   # turn off the Phase 1+2 generation pipeline
use_memories = false        # turn off read-path injection
```

## 1. Integration architecture: MCP + ingestion + hooks

```
+- W1 MCP tools (live Q&A) --------- ~/.codex/config.toml [mcp_servers.agentstore]
+- W2 rollout JSONL ingestion ------ ~/.codex/sessions/**/*.jsonl -> agentstore import codex
+- W3a hook injection (mechanism) -- [hooks.session_start] -> search_memory -> additionalContext
+- W3b hook capture (deterministic)  [hooks.stop/session_end/pre_compact] -> agentstore CLI writes
```

codex has a lifecycle hook system (`codex-rs/hooks/`, 14 events). A `command`-type handler
can **inject model context** via stdout JSON
`{"hookSpecificOutput":{"additionalContext":"..."}}` - a **mechanism guarantee**, same class
as the opencode plugin's first-message injection, not AGENTS.md model compliance. Writing
the config into `~/.codex/config.toml [hooks.*]` is enough; no plugin package needed. Note:
the config must be nested under the `[hooks]` table (top-level tables are ignored by strict
config parsing).

## 2. W1: MCP tools (zero change)

```toml
# ~/.codex/config.toml
[mcp_servers.agentstore]
url = "http://127.0.0.1:8080/mcp"          # StreamableHttp transport
```

The agentstore `/mcp` endpoint already exposes 10 tools, usable as-is.

## 3. W2: rollout JSONL ingestion

Storage format `~/.codex/sessions/rollout-<timestamp>-<uuid>.jsonl`, one `RolloutItem` per
line:

| Variant                         | Content                         | Import handling                              |
| ------------------------------- | ------------------------------- | -------------------------------------------- |
| `SessionMeta`                   | session metadata line           | -> session info (title/directory/timestamps) |
| `ResponseItem`                  | user/assistant messages etc.    | -> messages[]                                |
| `TurnContext`                   | turn context (cwd changes etc.) | ignored during import; restore uses its cwd  |
| other runtime metadata variants | -                               | skipped                                      |

Import pipeline: `_parse_rollout()` in `agentstore/codex_importer.py` + `agentstore import codex` - reuses
`POST /sessions/{sid}/messages` (`session_created_at`/`session_updated_at` anchor the real
times), CHUNK=50 batching + state-file resume; session_id uses the rollout UUID;
`metadata.source="codex"` anchors agent attribution.

## 4. W3: injection - hooks (mechanism) + AGENTS.md (model compliance)

- **session_start hook**: `~/.agentstore/codex-session-start-hook.sh` (reads hook input on
  stdin -> cwd basename as query -> search top5 -> additionalContext; any failure exits 0
  silently so the session is never disturbed). **Trust-model bypass**:
  `trusted_hash = sha256(sort_keys compact JSON of the normalized handler)`; setup writes
  `[hooks.state."<config-path>:session_start:0:0"]` directly - no TUI approval, no bypass
  flag needed.
- **AGENTS.md static instructions**: codex supports AGENTS.md (same semantics as opencode),
  but that is model compliance (advisory) - honestly labelled as an auxiliary channel.
- **Per-turn injection (user_prompt_submit) measured +1.2s per turn - unacceptable**; v1
  ships session_start only. Per-turn injection is future work pending a caching scheme.

## 5. Key gaps and fix conclusions (all closed)

| Gap                                                                                | Fix conclusion                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ---------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /sessions/{sid}/messages` did not pass metadata through                      | Fixed: the endpoint accepts `metadata.source`; first write anchors it, None does not overwrite                                                                                                                                                                                                                                                                                                                                   |
| import path did not write `sync/cursor.json` (sessions invisible to consolidation) | Fixed: enroll the cursor after import (minimal intrusion, consistent with sync semantics)                                                                                                                                                                                                                                                                                                                                        |
| MCP tools had no `app_id` project scoping                                          | Landed: MCP/REST gained `app_id`/`directory` params; the server replicates the plugin resolution logic (git remote owner-repo -> repo root name -> directory name); the write path back-resolves the directory anchor from meta.json via session_id. Known gap: historical memories (incl. episode/rule) have no app_id anchor and are invisible under strict scoping, so the session_start hook does not pass directory for now |

## 6. Mutual-exclusion governance vs native memory

- `setup --agent codex`: writes `[mcp_servers.agentstore]` + the `[memories]` double-off
  (TOML merge-write, not overwrite; original values backed up in the manifest);
  `uninstall` restores byte-for-byte.
- TOML editing is surgical (section-boundary text operations), preserving comments and
  formatting without a new dependency; setup only runs a `tomllib.loads` parse
  postcondition afterwards (not full schema validation or a dry-run pass).

## 7. Cross-agent restore conclusion

**Recommended: "native storage + read-side normalization + conversion at restore time",
not a unified storage format.**

```
S3 (native fidelity)                 read-side normalization          restore conversion
opencode/zl: export.json          ->  unified message iterator         opencode: direct write
codex: rollout.jsonl as-is        ->  (parsers feed consolidation/     codex same-agent: byte copy
                                      the memory track)                cross-agent: export <-> rollout converter
```

Rationale: (1) backups are zero-conversion, full fidelity (the precondition for lossless
restore); (2) the normalization parsers are a natural byproduct of the ingestion pipeline,
not extra work; (3) converters are independently testable - a new agent only adds a
writer + converter, existing data untouched; (4) re-evaluate a unified storage format when
the agent count reaches 4-5.

Lossy points (cross-agent restore can only be "readable + continuable"): reasoning chains,
compacted-state representations, system-instruction placement, sub-agent structure; tool
call mapping (tool part <-> function_call/-output) is mechanical and low-risk.

## 8. Non-goals (conclusions)

- **Cross-agent restore** (e.g. an opencode session -> codex) stays out of scope - that is
  format construction, not file copying. Same-agent restore = byte-level file copy (the
  rollout file is the database, no dependency on state_db; proven by the cross-device POC);
  path differences are handled by rewriting cwd in session_meta.
- sync_service polling of codex is already feasible: sessions are append-only JSONL files,
  so a filesystem target can detect increments by mtime/offset - simpler than API polling.
- Per-turn memory auto-injection and compaction/artifact capture: the hook system makes
  them mechanically feasible; v1 does not enable them (latency cost).
