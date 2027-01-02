# AgentStore Architecture

> Version: 0.0.3 | This document is strictly aligned with the code — every module, endpoint, and prefix can be verified in the repository.

## 1. What It Is

AgentStore is **Memory-as-a-Service for AI agents**: agent memories, sessions, and artifacts are persisted to **your own object storage bucket** (data sovereignty), delivered through four surfaces — the `agentstore` CLI, a REST API, an MCP server, and an OpenCode plugin. The key design constraint: **object storage is the authoritative persistence layer** (no external database). Local state is disposable: a default-on LanceDB read mirror at `~/.agentstore/vector-mirror` caches remote versions, and mem0's local state lives under `~/.agentstore/.mem0/`, where SQLite history `history.db` serves as per-node audit state and `config.json` stores mem0's anonymous ID.

## 2. Process Topology

```mermaid
flowchart LR
    subgraph DEV["Device"]
        OC["OpenCode<br/>TUI/VS Code"] -->|plugin hooks| API
        CLI["agentstore CLI"] --> API
        MCPc["Any MCP client"] -->|/mcp| API
    end
    subgraph SVC["AgentStore Service"]
        API["api_server.py<br/>FastAPI REST, 36 endpoints"] --> MS["MemoryService facade"]
        MCP["mcp_server.py<br/>10 tools"] --> MS
        MS --> MEM0[("mem0 engine")]
        MS --> ST[("storage/")]
        MS --> VS[("vector_stores/")]
        SYNC["sync_service<br/>background poller"] --> ST
        CONS["consolidation_service<br/>background distiller"] --> MS
    end
    subgraph STORE["Your Object Storage"]
        S3[("General bucket<br/>MinIO/EOS/S3-compatible")]
        VEC[("Vector backend<br/>lancedb_s3 default / mobilecloud / AWS / aliyun / qdrant")]
    end
    ST --> S3
    MEM0 --> VS --> VEC
    SYNC --> S3
```

- **Single process**: uvicorn serves `api_server:app` (127.0.0.1, default 8080); lifespan starts the MCP mount (`/mcp`), sync_service, and consolidation_service.
- **Two management modes**: daemon (`agentstore start`, setsid + pid file) or systemd (`agentstore service install`, foreground `serve` under Type=simple). `service install` is idempotent and self-detects fresh-vs-upgrade: it writes a marker-stamped unit, preserves the existing unit's port on upgrade, restarts an already-active service, and on fresh installs starts immediately only when credentials are filled (otherwise enable-only for next boot — no StartLimit crash-loop on placeholder credentials). `setup --write` chains into it automatically; `install.sh` refreshes the unit on upgrade; `uninstall --write` removes it.
- **Dual-bucket model**: the general bucket holds everything (memory metadata, sessions, artifacts, knowledge originals, cursors, locks); the vector backend holds only vectors (co-located `s3://bucket/vectors/` or a separate vector bucket).

## 3. Core Subsystems

**Memory lifecycle** — the end-to-end map for the subsystems below:

```mermaid
flowchart LR
    subgraph RT["Real-time capture"]
        P1["chat.message hook: buffer N user msgs, batch infer"]
        P2["mem add / MCP tools: type=memory"]
        P3["import docs: type=knowledge"]
        P4["tool.execute.after: artifact events or copies"]
    end
    subgraph OFF["Offline distillation (idle windows)"]
        S["sync: sessions/{uid}/{sid}/export.json"]
        E["_consolidate_one: type=episode"]
        R["_rules_pass: type=rule, from episodes"]
        D["_directives_pass: type=rule, from auto_capture"]
        PR["_profiles_pass: type=profile"]
        T["_tasks_pass: type=task"]
        S --> E --> R
        P1 --> D
        P2 --> D
        S --> PR
        S --> T
    end
    subgraph INJ["Injection (later sessions)"]
        I1["semantic channel: first-msg prior context + per-msg top-5"]
        I2["deterministic channel: GET /tasks/active?scene="]
        I3["every-5 save reminder; remember/recall trigger nudges"]
    end
    P1 --> V[("unified vectors: mem0 semantic + sigmoid-normalized BM25 hybrid; profiles appended separately")]
    P2 --> V
    P3 --> V
    E --> V
    R --> V
    D --> V
    PR --> V
    T --> V
    V --> I1
    T --> I2
```

Layer-by-layer transformation — source, stage, and principle:

| Layer       | `type`         | Transformation source                                                                                         | Stage                                            | Principle                                                                                                                                                                                                                                                                                                           |
| ----------- | -------------- | ------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Raw session | (non-vector)   | OpenCode message stream                                                                                       | real-time sync                                   | no transformation — zero-conversion storage; the `refs` anchor for everything downstream                                                                                                                                                                                                                            |
| Semantic    | `auto_capture` | user messages buffered by the plugin (whole batch)                                                            | on write (`capture_every` threshold, default 10) | mem0 LLM extracts facts/preferences/decisions from the batch, `infer=true`                                                                                                                                                                                                                                          |
| Semantic    | `memory`       | `mem add` (user/agent-initiated, `import opencode` history)                                                   | on write                                         | same as above; verbatim mode skips the LLM and stores the original text                                                                                                                                                                                                                                             |
| Knowledge   | `knowledge`    | `import docs` documents                                                                                       | on write                                         | verbatim chunking by default (zero LLM), or `infer` distillation                                                                                                                                                                                                                                                    |
| Episode     | `episode`      | full transcript of a finished session (export.json — **not** semantic memories!)                              | consolidation idle window                        | LLM reviews the whole session → goal/outcome/lesson; hash + `prompt_version` idempotency                                                                                                                                                                                                                            |
| Rule        | `rule`         | episode clusters (cross-episode commonality) **and** auto_capture clusters (cross-session user work patterns) | right after the episodes pass                    | embedding clustering → three deterministic gates (same scene / mutual neighbors / rare anchor 4-gram overlap, DF≤max(min_cluster, 5%·N)) → at most 1 LLM generalization per cluster; merges with unchanged fingerprints run zero-LLM. auto_capture clusters use `DIRECTIVE_PROMPT` and require ≥2 distinct sessions |
| Task card   | `task`         | interrupted sessions (unfinished todo + 30-min silence)                                                       | tasks pass                                       | `goal`/`current_step` required; `pending` read from todo.json deterministically (zero LLM); card auto-deleted on completion                                                                                                                                                                                         |

Key structural fact: **episodes are distilled from the session transcript, not from
semantic memories** — `auto_capture` and episodes are two parallel distillation
paths (real-time fragments vs. offline review), independent of each other.

Cross-cutting facts that do not belong to any single module:

- **Type discipline**: `add_messages` (`memory_service.py`) defaults `type=memory`;
  callers may override `type` via `request_metadata` (plugin auto-capture uses
  `auto_capture`); internal keys (`session_id`, `refs`) are protected from
  override. Bare CLI writes group into `manual-adds-{YYYYMMDD}-{device_id}` sessions
  (per-machine suffix isolates the aggregate across devices sharing one bucket).
- **Auto-capture internals** (`plugins/opencode/opencode-mem0.ts`):
  `extractUserText` keeps non-synthetic text parts, `<10` chars skipped;
  `flushCapture` fires when the buffer reaches `loadCaptureEvery()`
  (`plugins.agentstore.capture_every` in `config.yaml`, default 10, read fresh per check; `~/.agentstore/.mem0/settings.json` and legacy `~/.mem0/settings.json` fallback) and
  on `experimental.session.compacting` (`flush_reason` recorded); fire-and-forget
  with silent catch — service downtime never blocks chat.
- **Re-distillation**: `_pending_sessions` compares session `updated` timestamps
  plus `prompt_version` (cheap — no export.json download); re-distill deletes old
  episodes first (audit event `replaced`; the non-atomic window is an accepted
  design trade-off), then re-reads the full transcript and writes fresh ones.
- **Stat+ETag read cache** (`agentstore/storage/read_cache.py`): small JSON/text objects (sync cursors, consolidation state, usage state) are cached per process and revalidated with `HEAD` (ETag + size); `GET` runs only on first read or object change. Local writes update/invalidate the entry, so unchanged idle polls avoid body transfers while still paying one lightweight HEAD request. Large objects (session exports, artifacts, hashes sidecars) bypass the text cache.
- **Recall**: one unified vector collection for all `type`s; the semantic
  injection channel is type-agnostic (rules surface with `[Rule]`/`[Pitfall Rule]`/`[Troubleshooting Rule]`
  prefixes baked into the stored text by `compose_rule_text`), while task cards bypass search entirely via
  the deterministic `scene` channel.

### 3.1 MemoryService (`agentstore/memory_service.py`)

Unified facade over the mem0 engine:

- **Identity normalization**: one canonical namespace (`identity.user_id`); other user_ids are normalized with `metadata.origin_user_id` preserved.
- **Dual-track recall**: recall lean (raw plugin-captured messages at `recall/{uid}/{sid}/messages.json`) and full session backups (sync's export.json); `get_session_history` reads recall → sessions in order.
- **Startup guardrails**: embedder identity check (`vectors/_meta.json`, per-backend keys — vectors are only comparable within their model's semantic space); actionable error translations for the two highest-frequency startup failures (NoSuchBucket, missing fastembed).
- **Write-path gate**: migration lock (409 "migrating") and tombstone ("config expired") prevent silent write-split during migration windows.
- **Exact-duplicate defense**: mem0's own MD5 dedup only covers a semantic top-10 window, so identical text outside the window is written twice. The service therefore (a) sweeps exact-hash duplicates after every conversational `add_messages` (keeps the earliest, `duplicates_removed` in the response; knowledge chunk imports are exempt — cross-document identical chunks are legitimate provenance), and (b) deduplicates search results by content hash (best score wins) to hide legacy duplicates.
- **List ordering & cap**: `get_all_memories` sorts by `created_at` ascending (newest last — CLI bottom line is the latest) and reads at most `memory.list_top_k` (default 10000; mem0's own default of 20 silently truncates).
- **Session cascade delete**: `delete_session` removes memories with `metadata.session_id==sid` (episodes/tasks included), memories whose refs point at `/{sid}/` objects or at deleted memory ids (rules referencing episodes), all `recall/{uid}/{sid}/` and `sessions/{uid}/{sid}/` objects, and the sid entries in `sync/cursor.json` + `consolidation/state.json`.
- Auto-generated session ids are the `manual-adds-{YYYYMMDD}-{device_id}` daily aggregates (see Type discipline above); the legacy `session-{ts}-{uuid8}` per-call format is retired — second-granularity timestamps alone could collide and overwrite the shared recall object.

### 3.2 Configuration Hub (`agentstore/llm_client.py` `AgentStoreConfig`)

- Lookup chain: `$AGENTSTORE_CONFIG` > `~/.agentstore/config.yaml` > `./config.yaml`.
- `${VAR}` recursive substitution from process env; `env:` section injected into `os.environ` (setdefault); credential chain: `--exports` > `~/.agentstore/exports` (developer channel) > config literals (the end-user path).
- `build_mem0_config()` produces the mem0 engine config (vector_store / llm / embedder).

### 3.3 Storage Layer (`agentstore/storage/`)

- Two implementations: `S3FileStorage` (boto3, MinIO/EOS/S3-compatible) and `LocalFileStorage` (tests/demos), behind one `FileStorage` abstraction (open/store/list/delete/exists).
- **Concurrency primitives**: `put_if_absent` (S3 If-None-Match / local O_EXCL), `read_with_etag` + `put_if_match` (optimistic CAS) — the foundation for consolidation's distributed locks and state merge writes; S3 `NoSuchKey` uniformly translated to `FileNotFoundError`.

### 3.4 Vector Backends (`agentstore/vector_stores/`)

- **capabilities.py declaration table**: per-backend limits (topK, metadata constraints, distance metrics), validated at startup; out-of-range requests degrade gracefully (topK clamp, metadata packing/truncation).
- **Five backends**: `lancedb_s3` (default; LanceDB on S3, prefix isolation, recall-amplified filtering, `keyword_search` BM25 leg via auto-created FTS index on `payload_json` — ICU tokenizer for CJK — feeding mem0's hybrid fusion, graceful degradation; `list()` projects away the vector column via `.select()` on the empty query builder so full-pool scans read only `id`+`payload_json` (production 2026-12-03: 2.46GB → ~20MB per scan on a 21MB table; full-column fallback if `.select()` is unsupported); a one-shot open-time optimize fires when `table.stats()` fragment count exceeds `optimize_on_open_fragments` (default 20) so long-idle devices recover from uncompacted fragments without waiting for the 50-commit cadence), `mobilecloud` (topK≤30, metadata ≤10 keys/≤2048B), `s3_vectors` (AWS, mem0 built-in passthrough), `aliyun_oss_vectors` (REST + OSS4 signing, topK≤500, mock-level), `qdrant` (local embedded backend for tests/dev; no vector-bucket semantics).
- **Registration**: memory_service lazily registers providers into mem0's VectorStoreFactory; the embedder identity guardrail lives at the service layer across all backends.

### 3.5 Session Backup (`agentstore/sync_service.py`)

Background poller backing agent sessions up to the bucket (cross-device restore):

- **Multi-agent serve polling**: the `sync.targets` list in config drives polling — each target is either `{url, agent, directory}` (serve target) or `{type: filesystem, path, agent}` (Codex rollout import). The `sync_targets` property normalizes the list with backward compatibility to the legacy `sync.opencode_url` field. Any agent exposing the opencode REST protocol (`/project`, `/session`, `/session/{id}/message`, etc.) can be a target; opencode and zl are tested.
- **Three-tier serve autonomy per target**: probe configured URL → bootstrap scan 4096–4105 (other targets' configured ports excluded — never adopt) → **bootstrap a long-running serve** for the target agent (opencode or zl CLI) → exponential backoff on total failure (30s→10m cap, auto-resume). Probes verify identity via `/global/health` **plus** the `/path` state-directory app name (opencode-family forks like zl return identical health payloads — healthy-only probing once accepted a cross-wired target). A localhost target bootstraps on its **configured port** only (a busy configured port means refuse-and-warn, never silently rebind elsewhere — dynamic scanning once let one agent occupy another target's URL). The CLI binary is resolved via PATH with fallback to `~/.opencode/bin`, `~/.zhanlu/bin`, `~/.local/bin`, `~/bin` (systemd units often carry a minimal PATH). Only ever stops its own (local pid record `~/.agentstore/opencode-serve{-idx}.json` + agent+serve cmdline re-verification against pid reuse; reclaimed on agentstore stop; self-heals if killed; zombie children reaped every poll round).
- **Directory discovery**: `sync.directory: auto` lists all projects via `GET /project` and syncs each; single-directory mode also supported.
- **Incremental per-target cursor**: `sync/cursor-{idx}.json` (idx=0 → `cursor.json` for backward compat) tracks per-session `updated` timestamp + `project_id` (git project identity, unique across devices) + `directory` + message count + checkpoint `seq` + per-message content `hashes` + `snapshot_at`; export info carries `source_agent` (opencode / zl, used by restore for CLI routing).
- **Checkpoint+delta transcript layout**: `sessions/{uid}/{sid}/` holds `export.json` (checkpoint — full opencode-export-isomorphic snapshot, zero-conversion restore), `meta.json` (`{checkpoint_seq}`), `info.json` (session info overlay, KB-scale, refreshed on delta flushes), and `deltas/{seq:08d}-{msgid}.json` (per-message deltas, latest-wins per msgid), plus todo/diff mirrors. Active rounds flush only hash-changed messages as deltas; a full checkpoint rewrite fires only when the session has been quiet for `sync.export_quiet_seconds` (default 120s) or the last checkpoint exceeds `sync.export_max_staleness_seconds` (default 1800s — bounds backup lag for never-settling sessions; `quiet_seconds=0` restores legacy every-change behavior). A checkpoint write stores export.json + meta.json, then deletes superseded deltas (per-object, non-transactional — a died-mid-write meta.json conservatively keeps newer deltas). All readers assemble checkpoint→deltas→info overlay via `session_export.assemble` (session API, export CLI, consolidation, `get_session_history`).
- **Cross-platform restore**: `agentstore backup` uploads project sessions to S3 via all configured targets; `agentstore restore --all` matches sessions by **projectID** (not directory path) — the same git repo computes the same projectID on Linux/macOS/Windows, enabling true cross-platform restore. Restore detects the source agent from `export.json`'s `source_agent` field and routes import to the correct CLI (`opencode import` / `zl import`). Before restoring, compares local vs backup message counts: skip if local has more (`restore` reports "skip, local newer"), restore if backup has more, and rewrite `export.json`'s `directory` to the local path. Non-git projects fall back to directory path matching.

### 3.6 Consolidation (`agentstore/consolidation_service.py`)

Idle-time distillation of sessions into structured experience:

- **Distillation flow**: Session → Episode (goal/outcome/lesson) → Rule (cross-episode generalizations **and** cross-session work-pattern directives); plus an independent Session → Task branch (resumption cards for interrupted work — detected from session activity/todo state, **not** derived from rules).
- **Distributed coordination**: per-session locks (`consolidation/locks/{sid}.json`, S3 conditional writes, TTL 600s with crash takeover), state.json CAS merge writes (multi-device safe), in-process asyncio.Lock serializing manual/idle paths.
- **Passes**: `_consolidate_one` (LLM review of one session → episodes), `_rules_pass` (episode→rule: three polarities positive/warning/recovery; three deterministic gates against topic-blobbing — same-scene, mutual-neighbor, rare anchor 4-gram overlap; fingerprint idempotency, zero-LLM merges), `_directives_pass` (auto_capture→rule: clusters recurring user work patterns from `type=auto_capture` memories across ≥2 sessions; uses `DIRECTIVE_PROMPT` for LLM grouping + generalization; source=`consolidation-directive`; member-overlap ≥ max(3, 60%) absorption reuses existing entries against synonym re-generalization, raw cluster fingerprints recorded in `alias_fps` for idempotency; gated on an `auto_capture` counter maintained exactly like the rules gate's episode counter — see below), `_tasks_pass` (interruption detection via 30-min idle + unfinished todo → resumption card; auto-delete on completion), and `_profiles_pass` (entity persona pages from accumulated facts; default off).
- **Counter-gated pool fetches**: both the rules gate and the directives gate estimate growth via maintained per-device counters (`ep_count_by_device`, `ac_count_by_device`). The episode counter is fed by the per-session consolidation fold (each pass adds its own `created` count) plus the `register_episode_delta_hook` delete hook fired by `MemoryService`; the auto_capture counter is fed by `register_auto_capture_delta_hook`, fired by `MemoryService` on auto_capture writes (add-path increment from the request-metadata type) and deletes (pre-delete probe). A periodic `count_rows` predicate-pushdown recount self-corrects drift and initializes old state files; the full pool is fetched only when `est - baseline >= min_cluster`, and the baseline advances only when a pass actually executes. An idle round with closed gates performs **zero** pool scans.
- **Tasks fingerprint pre-check**: `_tasks_pass` records `cursor_updated` (the sync cursor's per-session `updated` timestamp) alongside each terminal outcome (`no_todo` marker, completion `done`, snapshot success); sessions whose cursor has not moved since the last evaluation are skipped **before** acquiring the distributed lock, eliminating the ~570 lock `open+remove` ops/round that idle churn previously produced against the 190-session sync cursor. `in_progress` cards are never skipped; failures never record a fingerprint.
- **Idle-loop exponential backoff**: consecutive rounds with no work grow the sleep interval exponentially (`interval·2^streak`, capped at `consolidation.idle_backoff_max_seconds`, default 600s); any sync-cursor activity change resets the streak at loop level, so active periods keep the base interval.
- **Rule rewrite semantics**: a grown cluster rewrites its rule (delete old vector entry, re-add with merged refs — zero LLM). Retired state fingerprints are marked `status=superseded` (+`superseded_by`), never key-deleted, because the CAS merge-write is union semantics and only key **values** propagate (same pattern as task `done` markers); a delete failure is fail-closed (no re-add, donor kept for next round) so duplicate rule copies cannot accumulate. State entries are **slim** (`{rule_id, member_ids, prompt_version, polarity, created_at}` plus lazily-added `status`/`superseded_by`/`alias_fps`) — the donor's `text`/`topic`/`refs` are re-fetched from mem0 by `rule_id` before any destructive step (re-fetch failure defers the merge, fail-closed). Rules entries persist in the split file `consolidation/rules-state.json` via union CAS; the main `state.json` writes `rules: {}` (preserving entries an old-version device wrote between our load and CAS — they are drained on the next round) once the split lands, and `_load_state` perpetually re-drains the legacy main `rules` key (old-version devices may re-populate it) with the split copy winning on fingerprint collision. On downgrade (new wiped `rules: {}`, old device loads), the old device re-registers existing rules via store dedup — churn, no duplicates. `agentstore consolidate gc` prunes superseded/404-dangling state entries via an independent CAS read-modify-write on **both** state files (dry-run by default).
- **Retry cap**: each session gets at most `max_retries=3`; permanently failed sessions stay retryable via `POST /consolidate/retry`.
- **Write + LLM egress redaction (optional, default off)**: `redaction.enabled` (legacy alias `consolidation.redaction.enabled`) masks credentials with typed placeholders (8 ordered classes in `agentstore/redaction.py`: private keys / URL credentials / cookies / bearer+JWT / API keys / emails / long numbers / high-entropy IDs) before memory writes and every LLM call (mem0 refinement, tagging, consolidation). Raw session/knowledge evidence objects stay verbatim; refs still trace back to the exact source.

### 3.7 Knowledge Memory (`agentstore/knowledge.py`)

Document RAG: **verbatim chunking by default** (infer=False, zero-LLM, free to import); originals are **content-addressed** at `knowledge/{uid}/{md5(content)}-{basename}` (same-named files from different directories never clobber; any content change = a new `doc_id`, a fresh full import, and the old version kept as an orphan — physical garbage collection is deferred); idempotent via manifest at `knowledge/{uid}/_index/{doc_id}.json` + per-chunk hashes; `knowledge get <source>` resolves the newest manifest by logical name; optional `--infer` for LLM distillation.

### 3.8 Rules / Episodes / Tasks / Migration

- `rule.py`: required schema (rule/polarity/refs/topic); deterministic polarity resolution (mixed clusters = recovery paths); global rule lock.
- `episode.py`: episode schema (goal/outcome/lesson/refs) with graceful degradation.
- `task.py`: resumption cards (goal/current_step required, blocker only when evidenced, pending read from todo.json deterministically); `GET /tasks/active?scene=` read surface; plugin injects interrupted tasks on first message.
- `migrate_service.py`: vector-backend migration — lock (TTL 1800s + grace + embedder identity hard check) → copy → auto coarse verify → tombstone; `migrate verify` (coarse/full read-only, exit codes); payload normalization + 1e-6 vector tolerance + truncation-aware subset comparison. `migrate reembed`: in-place re-embedding after a same-dimension embedder model switch (e.g. gte-large → multilingual-e5-large) — dry-run plan, service-must-be-stopped probe, batch `update` keeping ids/payloads, `vectors/_meta.json` identity refresh, idempotent reruns; the default fastembed model is `intfloat/multilingual-e5-large` (multilingual; measured 7-0-3 win over gte-large on Chinese recall).

### 3.9 REST Gateway (`api_server.py`, 36 endpoints)

User-facing endpoint reference with curl examples and pitfalls: [`docs/en/user/api.md`](../user/api.md). `/docs` serves Swagger UI from vendored assets (`agentstore/static/swagger-ui/`, no CDN dependency); `/redoc` disabled.

- **Mem0 v3-compatible subset**: `POST /v3/memories/{,/add/,/search/}`, `GET/PUT/DELETE /v1/memories/{id}`, `DELETE /v1/memories/` (user-wide, or scoped by `app_id`/`run_id`/`agent_id`), `/v1/memories/{id}/history/`, `/v1/entities/`, `/v1/ping/`, `/v1/event/{event_id}/` (async receipts).
- **Sessions**: `GET /sessions`, `/sessions/{sid}` (recall→sessions fallback), `DELETE /sessions/{sid}` (cascade: memories/objects/cursors), `/sessions/{sid}/episodes`, `POST /sessions/{sid}/messages` (importer path; optional `session_created_at`/`session_updated_at` carry source-side real times so import time is not recorded as session creation time).
- **Backup**: `POST /backups` (CLI exposes as `agentstore backup`), `GET /backups`, `GET /backups/{sid}`; restore: `POST /sessions/restore` (with projectID matching/path remapping/message-count protection).
- **Knowledge/Artifacts**: `POST /knowledge/docs`, `GET /knowledge/docs{,/content}`; `POST /artifacts{,/upload}`, `GET /artifacts{,/{id},/{id}/content}`, `PATCH /artifacts/{id}`, `DELETE /artifacts/{id}` (O(1) `_index` pointer resolution; multipart direct-to-S3, no base64 bloat; delete does not cascade).
- **Governance**: `GET /consolidate/status` (with live progress), `POST /consolidate/trigger` (async trigger), `POST /consolidate/retry`, `POST /consolidate/gc`, `GET /tasks/active`, `GET /health`, `GET /usage`.
- MCP mounted at `/mcp` (streamable HTTP); upstream errors become 502+JSON (never bare 500s); migration gate returns 409.

### 3.10 MCP Server (`mcp_server.py`)

10 tools (`@server.tool`): `add_memory` / `search_memory` / `get_memory` / `delete_memory` / `get_all_memories` / `save_artifact` / `get_artifact` / `list_artifacts` / `get_session_history` / `get_knowledge_doc` — the universal surface for any MCP client (Claude Code etc.).

### 3.11 CLI (`agentstore_cli/`)

- **Groups**: `mem`, `embedder`, `art`, `knowledge`, `import` (opencode/zl/codex/docs), `consolidate`, `migrate`, `storage`, `session`, `service`, `kmem`, `plugin`, plus plain commands `backup`/`restore`/`usage`/`doctor`/`setup`/`uninstall`/`version`/`start`/`stop`/`restart`/`status`/`logs`/`serve`.
- **daemon.py**: daemon lifecycle (pid/port/log files), credential merging, three-tier `stop` (pid → refuse-to-kill-systemd → port reverse-lookup fallback), `status` port fallback, MCP URL drift self-heal on start.
- **client.py**: thin REST client; URL resolution chain (`--url` > `$AGENTSTORE_URL` > port file > 8080); default 30s request timeout; inference-heavy commands opt into 600s.

### 3.12 OpenCode Plugin (`plugins/opencode/opencode-mem0.ts`, TypeScript)

- **Capture**: `chat.message` hook buffers each user message and submits the accumulated batch for distillation every `capture_every` messages (default 10, `plugins.agentstore` in `config.yaml`; fire-and-forget, silent on failure); leftover buffer flushes on `experimental.session.compacting`; `tool.execute.after` records artifact events for in-project writes and saves out-of-project, non-Git, allowlisted files as artifact copies otherwise (ignored paths skipped); `tool.execute.before` blocks writes to MEMORY.md. Compaction-side summary writes and recall searches are throttled per session (`compaction_min_interval_seconds`, default 1800; identical summaries deduped); automatic prompt/resume/error recall is throttled per session (`auto_recall_min_interval_seconds`, default 60). Explicit memory tool calls bypass these automatic-operation gates.
- **Injection**: first-message system context (memory count, top memories, three rule prefixes, interrupted tasks, scope guidance); transform hook is idempotent.
- **Robustness**: silent degradation when the service is unreachable; port resolution `$AGENTSTORE_URL` > port file > 8080.
- No `MEM0_API_KEY` required (self-hosted semantics; falls back to an `agentstore-local` placeholder).

## 4. Bucket Data Layout

| Prefix                                               | Content                                                                                                               | Writer                   |
| ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- | ------------------------ |
| `recall/{uid}/{sid}/messages.json`                   | raw plugin-captured messages                                                                                          | api_server (plugin POST) |
| `sessions/{uid}/{sid}/`                              | `export.json` checkpoint + `meta.json` + `info.json` + `deltas/` (+todo/diff) — full session backups (restore source) | sync_service             |
| `sync/cursor.json`                                   | sync cursor (updated/project_id/directory/count/seq/hashes/snapshot_at)                                               | sync_service             |
| `knowledge/{uid}/…`                                  | knowledge originals + `_index` pointers                                                                               | knowledge                |
| `artifacts/…`                                        | artifact files + `_index`                                                                                             | api_server               |
| `vectors/` + `vectors/_meta.json`                    | lancedb tables + embedder identity (per-backend)                                                                      | mem0/vector_stores       |
| `consolidation/{state.json,rules-state.json,locks/}` | distiller state machine / split rules state / per-session locks (episodes live in the vector collection)              | consolidation_service    |
| `migration/{lock.json,migrated.json}`                | migration lock / tombstone                                                                                            | migrate_service          |
| unified vector collection (`type=…`)                 | session memories / episodes / rules / tasks / knowledge in one table                                                  | mem0                     |

## 5. Key Design Decisions

1. **Object storage as the authoritative persistence layer**: zero external databases, full data sovereignty; local mirror/history state is disposable. The cost is consistency must be rebuilt with conditional writes/CAS/locks (encapsulated in the storage layer).
2. **Five-layer memory model**: Session (recall lean, full fidelity) / Semantic (LLM-distilled) / Knowledge (verbatim default) / Rule (three polarities, deterministic gates) / Task (resumption cards) — progressively distilled, independently recallable.
3. **Determinism first**: rule generation, task cards, and dedup are deterministic (anchor-ngram overlap, fingerprint hashes, todo.json reads); LLMs are used only for semantic distillation — controllable cost, reproducible results.
4. **Zero-config convergence**: sync's three-tier autonomy, `directory: auto`, `opencode_url` hidden behind defaults — the only user decision left is `sync.enabled`.
5. **Graceful degradation everywhere**: plugin silently degrades when the service is down; missing model weights, missing buckets, and port drift all surface as actionable guidance instead of raw tracebacks.
