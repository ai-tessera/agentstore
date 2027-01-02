# AgentStore User Manual

> Version: 0.0.3. For end users — everything runs through the `agentstore` CLI.

## 1. What It Is

A **cloud-backed memory for your AI agent** — memories, sessions, and artifacts stored in **your own object storage bucket**. You own the data; switching machines is a one-command restore. With OpenCode connected, the agent remembers lessons automatically, interrupted tasks resurface, and every session is backed up.

## 2. How Memory Works

Six kinds of memories, two timelines, one recall surface.

### 2.1 The six kinds

| Kind           | Where it comes from                                                                            | Available                     |
| -------------- | ---------------------------------------------------------------------------------------------- | ----------------------------- |
| `memory`       | facts you save (`mem add`) or the agent saves via its tools                                    | immediately                   |
| `auto_capture` | user messages the OpenCode plugin distills in batches                                          | immediately                   |
| `knowledge`    | document chunks from `agentstore import docs`                                                  | immediately                   |
| `episode`      | a session distilled into goal / outcome / lesson                                               | after idle-time consolidation |
| `rule`         | cross-episode generalizations, prefixed `[Rule]` / `[Pitfall Rule]` / `[Troubleshooting Rule]` | after consolidation           |
| `task`         | resumption card for interrupted work; auto-deleted when the work completes                     | after consolidation           |

### 2.2 Two timelines

```mermaid
flowchart LR
    subgraph RT["Real-time (while you chat)"]
        A["user messages"] -->|plugin buffers N messages| B["batch distill"]
        C["mem add / agent tools"] --> D["direct write"]
        E["import docs"] --> F["verbatim chunks"]
    end
    subgraph OFF["Offline (idle windows)"]
        G["session backup export.json"] --> H["episodes"]
        H --> I["rules"]
        G --> J["task cards"]
    end
    B --> V[("unified vector store, hybrid search")]
    D --> V
    F --> V
    H --> V
    I --> V
    J --> V
```

Real-time writes are searchable seconds later. Offline distillation re-reads the
**full session transcript** (not the already-distilled memories), so episodes do
not depend on what auto-capture happened to catch. A session that gains new
messages is re-distilled from scratch (old episodes replaced, audit-logged);
bumping the distiller's prompt version re-distills everything.

### 2.3 When memories join the conversation

| Moment                                  | What gets injected                                                                                         |
| --------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| first message of a session              | prior-context block: memory counts, top memories, rules, interrupted task cards                            |
| messages (throttled per session)        | up to 5 relevant memories (`Relevant memories`), at most once per `auto_recall_min_interval_seconds` (60s) |
| task cards                              | deterministic — always injected for the matching project+branch scene                                      |
| every 5th message                       | a reminder for the agent to save new decisions itself                                                      |
| "remember / recall / 记住" in a message | an explicit save/search nudge                                                                              |

### 2.4 Tuning

- **Batch size**: `plugins.agentstore.capture_every` in `~/.agentstore/config.yaml`
  (default 10, applies live — no restart; `~/.agentstore/.mem0/settings.json`
  and legacy `~/.mem0/settings.json` still provide per-key fallback). Leftover buffered messages flush before context
  compaction; on process exit an un-flushed remainder (< N) is lost, and
  consolidation is the backstop.
- **Automatic-operation throttles**: `plugins.agentstore.compaction_min_interval_seconds` (default 1800) and `plugins.agentstore.auto_recall_min_interval_seconds` (default 60); `0` disables a throttle. The compaction gate covers pre-compaction `session_state` summary writes (identical summaries are also deduplicated) and compaction-time recall searches; the auto-recall gate covers prompt, resume, and bash-error recall searches. Explicit `add_memory`/`search_memories` are not throttled.
- **Artifact auto-capture**: after write/edit tools, files inside the current project
  only record an `artifact_event` memory, while out-of-project documents/images are
  archived as artifacts (60-second per-path debounce). Files inside another Git
  repository are skipped, so editing a sibling repo from this session does not create
  unexpected artifacts. Set `artifact_capture: false` under `plugins.agentstore`
  in `config.yaml` to disable auto-capture (the explicit `save_artifact` tool
  still works), or set `artifact_ignore_paths: ["/tmp/opencode", "~/scratch"]`
  to ignore paths (path-boundary prefix match, `~` expansion, relative paths
  resolved against the launch/session directory); restart OpenCode/zl after changing. Plugin
  options can further adjust artifact behavior: `artifactCapture: false` or config
  `artifact_capture: false` disables capture, `artifactIgnorePaths` is unioned
  with the config list, and `artifactExtensions` overrides the config extension
  list. `~/.agentstore/.mem0/settings.json` and legacy `~/.mem0/settings.json`
  remain per-key fallbacks, and `plugins.agentstore.opencode` / `.zl` allow
  per-host overrides.
- **Disable the idle loop**: `consolidation.auto: false` in `config.yaml`, then
  `agentstore consolidate trigger` manually when you want a round.
- **Session backup cadence**: sync writes per-message deltas while a session is
  active and rewrites the full transcript checkpoint only after
  `sync.export_quiet_seconds` (default 120s) of quiet, or at the latest after
  `sync.export_max_staleness_seconds` (default 1800s). Set
  `sync.export_quiet_seconds: 0` for the legacy every-change full export.
- **Mask credentials in memory writes and LLM egress** (optional, default off):
  `redaction.enabled: true` replaces credentials with typed placeholders
  (private keys, URL credentials, cookies, bearer/JWT, API keys, emails, long
  numbers, high-entropy IDs) before memory writes and every LLM call (mem0
  refinement, tagging, consolidation). Raw session and knowledge-source
  evidence objects stay verbatim so refs and replay remain exact. The legacy
  `consolidation.redaction.enabled` key is still accepted.

### 2.5 Local state and telemetry

- **Where local state lives**: mem0 files are unified under `~/.agentstore/.mem0/`: `history.db` (per-node audit history, not authoritative memory data), `config.json` (mem0 anonymous ID, etc.), and possible `migrations_*` lock directories; plugin JSON state (`settings.json`, `capture-buffer-*.json`, `categories_setup.json`) lives in the same directory. These local files are disposable; authoritative data lives in the object storage bucket. Legacy `~/.mem0/history.db` and `~/.agentstore/history.db` are not migrated automatically; old `~/.mem0/settings.json` and `categories_setup.json` are only read as fallbacks when needed; old `capture-buffer-*.json` files are migrated to the new directory and removed on first plugin startup (a corrupt old file is left untouched). Delete old history databases manually once you no longer need them.
- **Telemetry is off by default**: AgentStore injects `MEM0_TELEMETRY=false` before the first mem0 import (see `env.MEM0_TELEMETRY` in `config.yaml`); mem0 itself defaults to on, so AgentStore must turn it off explicitly. For troubleshooting or statistics you can set `env.MEM0_TELEMETRY` or the shell environment to `"true"` and restart the service.
- **Risks of enabling telemetry**: when on, mem0 sends anonymous usage events to PostHog (`us.i.posthog.com`) containing an unsalted MD5 user identifier, anonymous UUID, system fingerprint (OS/architecture/Python version, etc.), configuration names such as collection/provider, and source IP; it does not include memory text, queries, or file paths, but it can still expose deployment-environment details. Keep it `"false"` for private or sensitive deployments. `MEM0_TELEMETRY_SAMPLE_RATE=0` is not a full off switch: sampling only drops regular events, while lifecycle events such as `mem0.init` and `$identify` still fire; use `MEM0_TELEMETRY=false` to disable telemetry completely.

## 3. Install (zero Python required)

```bash
# Linux x86_64; on macOS use darwin-arm64 in both the URL and archive name
TAG=$(curl -fsSL --max-time 30 https://api.github.com/repos/ai-tessera/agentstore/releases/latest | grep '"tag_name"' | cut -d'"' -f4)
wget -c "https://github.com/ai-tessera/agentstore/releases/download/${TAG}/agentstore-${TAG#v}-linux-x86_64.tar.xz"
tar -xf agentstore-*-linux-x86_64.tar.xz && cd agentstore-*    # macOS: darwin-arm64 package
./install.sh                     # runtime + CLI + plugin + config template
vi ~/.agentstore/config.yaml     # storage.s3: bucket endpoint/AK/SK; llm.config: gateway URL + key
agentstore embedder prefetch     # fastembed weights only; custom embedder services skip this
agentstore setup --write --port auto  # merges OpenCode config + installs systemd service
                                      # codex users instead: agentstore setup --agent codex --write --port auto
                                      # OpenCode + Codex: run both setup commands
agentstore doctor
```

Before continuing, replace the placeholder S3 and LLM credentials in `~/.agentstore/config.yaml`.
You can copy [Appendix A](#appendix-a-complete-configuration-example) as a starting point; see the
[configuration reference](conf.md) for every supported option and its default.

`agentstore embedder prefetch` is an independent, resumable step instead of an implicit download
during the first service start. It is a no-op when the configured embedder is a custom service
(`ollama`, `openai`, etc.), and it skips the download when a complete fastembed cache already
exists. To reuse an existing cache:

```bash
agentstore embedder prefetch --cache-dir /data/fastembed-cache --check
```

Set the same directory as `env.FASTEMBED_CACHE_PATH` in `config.yaml` so the service uses it.
If the download is not possible now, `agentstore setup --write` will not start the service for a
`fastembed` embedder; run the prefetch command and re-run setup. This avoids a service crash-loop
while the model is missing. A custom embedder service (`ollama`, `openai`, etc.) skips this check
entirely, so setup continues normally without fastembed. The first download can take several minutes;
wait for `fastembed model ready: <model>` before continuing. The command also prints the `Cache` and
`Snapshot` paths so you can verify where the weights were stored.

No bucket yet? You can trial on the local filesystem backend (no bucket credentials — the refinement
LLM still needs configuration) — see §7 Deployment Topologies (trial mode has data-loss and
no-migration caveats; production = S3).

`setup --write` installs the auto-start service automatically on supported hosts (Linux: systemd user
unit; macOS: launchd LaunchAgent `~/Library/LaunchAgents/com.agentstore.server.plist`): with credentials
already filled the service starts immediately; with placeholders still in config.yaml it is
enable-only (Linux: starts on next boot — run `systemctl --user start agentstore` after filling them;
macOS: loads on next login — run `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.agentstore.server.plist`
after filling them).
No supported service manager (containers): use `agentstore start && agentstore doctor` instead.
Under launchd, manage with `launchctl kickstart -k gui/$(id -u)/com.agentstore.server` (restart) —
`agentstore stop` refuses with guidance while the service is launchd-managed (KeepAlive would respawn it).
On Linux the unit is `~/.config/systemd/user/agentstore.service`; manage it with
`systemctl --user start|stop|restart|status agentstore`, not `agentstore start/stop`. Run
`loginctl enable-linger $USER` if the service must start at boot without waiting for a login. Setup keeps an
existing `config.yaml` and creates a timestamped `opencode.json` backup before merging the OpenCode config.

**Port**: `setup --write` chooses a free local port automatically (`--port auto` is explicit;
`--port <p>` pins one). The actual port is recorded in `~/.agentstore/agentstore.port`; the CLI,
plugin, and doctor read it from there. If a later change is needed, keep the configuration in
sync in this order:

```bash
agentstore setup --write --port 9999   # rewrites service port, port file, and opencode MCP URL
systemctl --user restart agentstore
# Fully quit and restart OpenCode/zl so the plugin and MCP client reconnect.
agentstore doctor
curl -fsS "http://127.0.0.1:$(cat ~/.agentstore/agentstore.port)/health"
```

`agentstore service install --port <p>` remains a low-level option, but it does not replace the
client restart. If `AGENTSTORE_URL` is exported in your shell, remove it or update it after a port
change: it has higher priority than the port file and is only meant for raw MCP clients. Also update
any raw MCP client that embeds `http://127.0.0.1:<port>/mcp/` directly.

Install output (abridged):

```
=== AgentStore installation (portable runtime) ===
runtime → /home/you/.agentstore/runtime
CLI shim → /home/you/.local/bin/agentstore
plugin installed → /home/you/.agentstore/plugins/opencode
config template → /home/you/.agentstore/config.yaml
=== installation complete ===
```

If your shell cannot find `agentstore`, add the CLI shim directory to `PATH`:

```bash
export PATH="${HOME}/.local/bin:${PATH}"
```

`agentstore doctor` when healthy:

```
│ Credential exports (VECTOR_ACCESS_KEY) │ ✅ │ Set                            │
│ S3 endpoint                            │ ✅ │ http://localhost:9000      │
│ AgentStore service                     │ ✅ │ http://127.0.0.1:8081 (0.0.3)  │
│ LLM endpoint                           │ ✅ │ http://your-gateway/v1          │
│ fastembed dependency                   │ ✅ │ Installed                      │
│ S3 bucket (your-bucket)                │ ✅ │ Read/write ok                  │
```

Finish with an end-to-end write/recall smoke test (LLM refinement, embeddings, S3, and vector search):

```bash
agentstore mem add "I like jackfruit"
# ✅ Stored 1 memories (id: <uuid>, session: manual-adds-<date>-<device>)
agentstore mem search "What fruit do I like?" --top-k 2
# The top hit should say that you like jackfruit.
```

macOS "unverified developer": `xattr -dr com.apple.quarantine ~/.agentstore/runtime`.

## 4. Daily Use

### 4.1 Memories (mem)

```bash
agentstore mem add "Production bucket is example-bucket on MinIO localhost:9000"
# ✅ Stored 1 memories (id: b794bbd5-3d43-4ba5-aec5-…, session: manual-adds-20261111-devbox-a1b2c3)
agentstore mem add "HF mirror is the fast path for model downloads" --tags 网络代理,环境坑
agentstore mem add "Belongs to the POS project" --session pos-migration   # group into a named session
# Bare `mem add` (no --session) is grouped into a daily aggregate session
# `manual-adds-{YYYYMMDD}-{device_id}` instead of spawning a single-message session
# per call; the device suffix keeps machines sharing one bucket isolated.

agentstore mem search "where is the production bucket" --top-k 3
#               Search 'where is the production bucket' (2 results)
# ┌──────────┬────────────────────────────────────────────────────┐
# │    Score │ Memory                                             │
# │    0.855 │ Production bucket is example-bucket on MinIO loc… │
# └──────────┴────────────────────────────────────────────────────┘

agentstore mem list                    # full UUIDs + created-at + type + tags columns, newest last
agentstore mem list --size 50 --page 2 # server-side pagination with a page footer
agentstore mem tag <id> --add 环境坑    # hand-maintain tags (merged with auto-suggested ones)
agentstore mem get <id>                # single memory (JSON)
agentstore mem delete <id>
```

**Tags**: memories carry a system `type` (memory/knowledge/episode/rule/task) plus free-form `tags[]`.
Infer-mode writes get 1–3 topic tags auto-suggested per batch (LLM, best-effort with a shared
vocabulary); manual tags via `--tags` / `mem tag` always win — auto-suggestions merge in, never
overwrite. Verbatim writes stay untagged unless `--tags` is given.

With OpenCode connected you rarely `add` manually — the plugin buffers user messages and distills the whole batch every `plugins.agentstore.capture_every` messages (default 10; for example set `capture_every: 5` in `config.yaml`), flushing any remainder before context compaction.

> Writing the exact same text twice never duplicates: the service sweeps exact-hash
> duplicates after every write (keeps the earliest, prints `dedup: cleaned N duplicates`),
> and search results are deduplicated by content hash as well.

> **Relevance score semantics**: retrieval is hybrid by default — the memory engine fuses
> vector similarity with a sigmoid-normalized BM25 full-text leg into one [0,1] score; profile pages are appended in a separate channel.
> Keyword-bearing queries (CVE IDs, model names, error strings) now hit exact matches even
> when short "hub" memories sit close to every query in vector space. Set
> `vector_store.lancedb_s3.hybrid: false` to disable the full-text leg; the service also
> degrades to pure vector search automatically if the FTS index is unavailable.

### 4.2 Knowledge Base (import docs, RAG)

```bash
agentstore import docs ./docs --write     # verbatim chunks, zero LLM cost, idempotent
#  Knowledge import plan: ./docs (1 docs, mode: verbatim)
# ┌──────────┬────────┬────────┬────────┬────────┐
# │ Document │ Chunks │    New │ Skipp… │ Notes  │
# │ manual.md│     21 │     21 │      0 │        │
# 1/1 ✅ manual.md (21 new / 0 skipped → 21 memories)
# Import complete: success 1, failed 0, new chunks 21, new memories 21
agentstore import docs ./docs --write     # re-run: 0 new (idempotent)
agentstore knowledge list                 # document inventory
agentstore mem search "how do I configure the vector bucket"   # knowledge joins unified recall
```

> Documents are content-addressed (`knowledge/{user}/{md5(content)}-{filename}`):
> same content + same name = idempotent skip; **any content change = a brand-new
> document** (all chunks re-imported; the old version is kept as-is and never
> overwritten). Same-named files from different directories no longer clobber
> each other. `knowledge get <source>` returns the latest version of that name.

### 4.3 Session Backup & Cross-Device Restore (backup/restore)

> **Cross-device restore matches by git project identity (projectID), not directory path.**
>
> The same git repo computes the same projectID on any device (source: `git remote origin` →
> root commit hash). Linux `/home/hehe/work/agentstore`, macOS `/Users/hehe/work/agentstore`,
> and Windows `C:\Users\hehe\work\agentstore` all match correctly — true cross-platform restore.
>
> **Message count protection**: restore compares local vs backup message counts — skips if
> local has more (avoids overwriting newer data), restores if backup has more. Non-git projects
> fall back to directory path matching.

```bash
# just set sync.enabled: true in config.yaml — the serve is auto-probed/bootstrapped
agentstore backup                          # back up sessions to S3 (all discovered projects with directory: auto)
agentstore restore ses_xxxx                # restore one session into the current project
agentstore restore --all                   # restore all sessions matching current projectID
zl run --session ses_xxxx "continue"       # zl sessions restore with `zl import`, opencode with `opencode import`
```

> Backups are **incremental**: while you are typing, only changed messages are
> written as small delta objects; the full transcript (`export.json` checkpoint)
> is rewritten once the session has been quiet for ~2 minutes (tunable, see §2.4).
> Restore always reads the assembled latest state — checkpoints and deltas alike.

> Sessions without full-fidelity backups (backup never ran on the source machine) are marked
> recall-only and skipped, with a warning. `restore --all` reports
> `Batch restore completed: imported X sessions` plus per-skip lines —
> `Skipped Y locally newer sessions`, `Skipped Z sessions from other projects`,
> and `N sessions have no full-fidelity backup (recall-only)`.
>
> **Restore behavior**: `restore --all` restores sessions one at a time via `opencode import` or `zl import`
> (auto-detected from `source_agent` in the backup's export.json). Each session becomes visible in
> `opencode /sessions` or `zl /sessions` immediately after its import completes,
> so you will see the session count grow incrementally (this is expected).
> Restoring 60 sessions takes approximately 1-2 minutes.

```bash
agentstore session show <id>              # full message timeline
agentstore session replay <id>            # episode timeline (falls back to messages when not consolidated)
agentstore session replay <id> -t 200     # truncate each message to 200 chars
```

> Message output distinguishes roles by prefix: `[user] >` for prompts,
> `[assistant]` (indented) for LLM replies, `[system] $` / `[tool] #`.
> `session list` shows title, created_at and updated_at (source-side real times
> for imported sessions), sorted oldest-to-newest by update time.
> **Only native agent sessions are listed by default** (OpenCode/zl IDs look like
> `ses_` + base62 with no inner underscore; codex IDs are plain UUIDs). The
> following are hidden by default —
> `session list --all` shows everything, with per-category hidden counts:
>
> - Legacy auto wrapper sessions: `session-{ts}-{uuid8}` (from bare `mem add`)
> - Plugin memory-capture sessions: `ses_{unixts}_{hex6}` (generated by the
>   opencode-mem0 plugin's `generateSessionId`, not native OpenCode IDs)
> - Internal sessions: `manual-adds-{date}-{device_id}` daily aggregates, `ses_agentstore_*`
>   rebuild sessions, etc.

```bash
agentstore session delete <id>            # delete a session and cascade (asks for confirmation)
agentstore session delete <id> --yes      # skip confirmation
```

> `session delete` removes, irreversibly: memories distilled from that session
> (including episodes/tasks derived from it and rules referencing them), the raw
> `recall/` capture and `sessions/` backup objects, and its entries in the
> sync/consolidation cursors.

### 4.4 Episodes / Rules / Tasks (automatic, zero-touch)

- **Episodes**: sessions distilled into goal/outcome/lesson during idle time; `agentstore consolidate status` to inspect (live phase/progress/trigger source), `agentstore consolidate trigger` to fire asynchronously (polls progress until done; `--no-wait` returns immediately). Set `consolidation.auto: false` to disable the idle loop (manual trigger only)
- **Rules**: cross-episode generalizations and cross-session work-pattern directives auto-injected next session ([Rule] / [Pitfall Rule] / [Troubleshooting Rule])
- **Task resumption**: interrupted work gets a resumption card; the plugin reminds you to "pick up where you left off"
- **Retrying failures**: a session that exhausts retries (default 3) is parked as permanently failed and skipped by the idle loop; `agentstore consolidate retry` resets all parked sessions (or `-s <id>` repeatedly for selected ones) so the idle loop picks them up again; `--force` additionally fires a round right away (asynchronous like `trigger` — polls progress until done, `--no-wait` returns immediately)
- **State housekeeping**: rule rewrites retire old state fingerprints as `superseded` (kept for lineage, excluded from counts); `agentstore consolidate gc` prunes superseded entries and state rows whose vector record is gone (dry-run by default, `--write` to apply). `consolidate status` shows active rules plus a dim `+ N retired` hint when garbage exists

### 4.5 Artifacts (art)

```bash
agentstore art save ./report.pdf --desc "Q3 report" --tags "report,q3"
# ✅ Artifact saved: art-a1b2c3d4 (1.2MB)
#    file:///…/artifacts/default/cli/art-a1b2c3d4.pdf
agentstore art list --size 20 --page 1                  # metadata only, paginated
agentstore art update art-a1b2c3d4 --desc "Q3 final" --tags "report,final"
agentstore art get art-a1b2c3d4 -o /tmp/report.pdf   # downloads raw bytes via /content endpoint
agentstore art delete art-a1b2c3d4                    # explicit delete (does not cascade with session deletion)
```

### 4.6 REST API & Interactive Docs

Everything the CLI does is also a REST endpoint on `http://127.0.0.1:8080`
(no auth — loopback-only by design). Interactive Swagger UI at
`http://127.0.0.1:8080/docs` (assets vendored, works with no CDN access);
raw schema at `/openapi.json`. Full endpoint reference with curl examples
and pitfalls: [api.md](api.md). From another machine, forward the port:
`ssh -L 8080:127.0.0.1:8080 <host>`. MCP tools mount at `/mcp`.

### 4.7 Plugins (plugin)

Each agent plugin directory under `~/.agentstore/plugins/` carries a
`.agentstore-plugin.json` manifest (package name/version, install time, install
source, minimum AgentStore service version, host-agent version constraint) —
upgrades are no longer blind `rm + cp`, and compatibility is checked against the
live service and the host binary:

```bash
agentstore plugin list
# ┌──────────┬───────────────────────────┬───────┬──────────────┬───────────────┬────────────┐
# │ Directory│ Package@version           │ Agent │ Source       │ Service compat│ Host compat│
# │ opencode │ @agentstore/opencode-…    │ openc…│ bundled:0.0… │ ok (0.0.1)    │ ok (1.19.4)│
# └──────────┴───────────────────────────┴───────┴──────────────┴───────────────┴────────────┘
agentstore plugin install opencode --from ./plugins/opencode [--force]
agentstore plugin uninstall opencode          # preview (default) — config reverse-merge +
                                              # governance hooks (e.g. kmem enable) shown
agentstore plugin uninstall opencode --write  # execute; --keep-dir preserves the plugin files
```

- `install` copies the plugin, writes the `.agentstore-agent` marker and the
  manifest (`source: bundled:<version>`). The release package's `install.sh`
  already does this; the CLI form is for manual re-installs. Plugins installed
  by older releases show `legacy (no manifest)` — re-run the new `install.sh`
  to stamp them.
- Service compat = manifest `agentstore_min_version` vs `/health` version
  (hard-block below it); host compat = the agent's host constraint vs
  `<host> --version` (opencode `>=1.19.0 <2.0.0`; zl `>=1.7.1` against its
  brand version — the underlying opencode version is not exposed and not
  tracked). When the service is unreachable or the version cannot be
  determined, the check degrades to `unknown`/`skipped` — never a silent pass.
- `uninstall` reverses each agent's integration declaratively (specs in
  `agentstore_cli/agent_specs/`), including zl's kmem re-enable; it does **not**
  touch memories, sessions, or `config.yaml`.

## 5. Service Management

```bash
agentstore start|stop|restart|status|logs -n 50|version
agentstore -v | --version           # print version and exit (terse)
agentstore service install      # auto-start — Linux systemd user unit, macOS launchd LaunchAgent
                                # (~/Library/LaunchAgents/com.agentstore.server.plist); idempotent:
                                # safe to re-run; fresh install starts immediately only when
                                # credentials are filled (otherwise enable-only, takes effect on
                                # next boot/login; local storage backend needs no bucket credentials
                                # and starts immediately); upgrade preserves the existing unit/plist
                                # port and restarts the active service
agentstore service uninstall    # unit/plist removed; drop-in overrides (~/.config/systemd/user/agentstore.service.d/) kept
```

## 6. Upgrade & Uninstall

```bash
# Upgrade: re-run the new package's ./install.sh (auto-stops the service, keeps your
# config, prints old → new version; under systemd the unit is refreshed via
# `service install` — port preserved, service restarted, new version active)
./install.sh
# Uninstall: preview → execute (precise reversal of the OpenCode config merge;
# credentials and bucket data are kept by default; the systemd unit is removed
# automatically on --write)
agentstore uninstall
agentstore uninstall --write          # removes runtime/plugin/CLI, keeps config.yaml/exports
agentstore uninstall --write --purge  # also removes credentials (bucket data is never touched)
```

## 7. Deployment Topologies

AgentStore is built around the **S3 backend as the source of truth**. The service always binds
`127.0.0.1` — there is no LAN client/server mode; memory is shared through the bucket, never
through the service port. Two supported shapes:

### Shape 1 — S3 backend (production, recommended)

Every machine runs the full bundle (plugin + service), all pointing at the same bucket:

```
laptop  ── plugin + service ──┐
                              ├──► one S3 bucket (memories / vectors / sessions / artifacts / usage)
desktop ── plugin + service ──┘
```

- Multi-writer coordination is built in: device-scoped state keys, CAS merge, a global lock for
  rule consolidation — just use the same endpoint/bucket/credentials on every machine, nothing else;
- Cross-device resume works out of the box: each service's syncer backs up its own local OpenCode
  sessions, and `agentstore restore` on another machine imports them;
- Consolidation load is shared automatically (whichever machine is idle acquires the lock and runs
  the round); keep versions roughly aligned across machines and upgrade them together.

No bucket at hand? Local MinIO in three commands (genuine S3 backend, trial-to-production with zero
switching cost):

```bash
docker run -d --name minio -p 9000:9000 -p 9001:9001 -v minio-data:/data \
  -e MINIO_ROOT_USER=admin -e MINIO_ROOT_PASSWORD=<strong-password> \
  minio/minio server /data --console-address ":9001"
docker exec minio mc alias set local http://127.0.0.1:9000 admin <strong-password>
docker exec minio mc mb local/agentstore-demo
# then in ~/.agentstore/config.yaml storage.s3: endpoint_url http://127.0.0.1:9000,
# bucket agentstore-demo, access_key admin, secret_key <strong-password>
```

### Shape 2 — Local filesystem backend (trial only)

No bucket and no bucket credentials — while the full memory pipeline
(refine → vectors → recall → consolidation) runs against a local directory. Intended for evaluation
and first-contact trial. Storage and vectors switch to local, but **the refinement LLM still needs
explicit configuration**: memory refinement calls an LLM on every write, so `llm.config` must point
at something real — your gateway / an OpenAI-compatible API, or your own Ollama if you actually run
one (do not assume it exists). Coordinated changes in `~/.agentstore/config.yaml`:

```yaml
storage:
  backend: local
  path: ~/.agentstore/data
  # (the s3: section can stay untouched — it is ignored under the local backend)

vector_store:
  provider: qdrant
  qdrant:
    path: ~/.agentstore/qdrant
    collection_name: mem0
    embedding_model_dims:
      2560 # must match the embedder: ollama qwen3-embedding:4b = 2560;
      # fastembed e5-large/gte-large = 1024

llm:
  provider: openai # ← configure explicitly: gateway / OpenAI-compatible API,
  config: #   or provider: ollama only if you really run one
    model: <your-model>
    openai_base_url: <your-gateway-or-api-url>
    api_key: ${LLM_API_KEY}
    max_tokens: 8192

# embedder: fastembed is the zero-deploy local option (shipped in the portable runtime package);
# ollama embedding works too if you run ollama — see the embedder section in config.yaml
```

With `backend: local`, `agentstore setup` and `agentstore service install` automatically skip the
bucket-credential gate, so the systemd service starts immediately.

⚠️ **Read before putting anything you care about into local mode** — everything lives in one
directory on one machine. What a node/disk failure means:

| Data                                                   | On node/disk failure                                        |
| ------------------------------------------------------ | ----------------------------------------------------------- |
| OpenCode's own sessions (local `opencode.db`)          | ✅ Unaffected — independent of AgentStore's storage backend |
| Session-derived memories (facts / episodes / rules)    | ⚠️ Lost, but regenerable by re-import — with variation      |
| Knowledge imports                                      | ⚠️ Lost, regenerable from the source documents              |
| Manually added memories (`mem add`, no session source) | ❌ Permanently lost                                         |
| Artifacts                                              | ❌ Permanently lost                                         |

Also note: local mode has **no cross-device capability** and **no local→S3 migration path** —
switching to S3 later starts a fresh memory base. Once evaluation turns into real use, move to
Shape 1 (the MinIO quickstart above is the lowest-friction bridge).

### Shape 3 — Multiple coding agents on one memory pool (OpenCode + zl)

AgentStore also serves **zl (Zhanlu CLI)**, an OpenCode v1.19.3 derivative, as a second coding
agent. Both agents share one memory pool: memories are keyed by user (identity is flattened) and
`app_id` resolves from the project (git remote/repo name) — so in the same project, zl and
OpenCode read and write the **same** memories and sessions, and either agent can restore a
session the other one started. Every memory and session records which agent produced it
(`metadata.source`, shown as the **Agent** column in `agentstore session list`), so origin stays
observable without partitioning the pool.

Setup and plugin layout:

```bash
agentstore setup --agent zl --write   # or --agent all for both
```

- zl gets its **own plugin copy** at `~/.agentstore/plugins/zhanlu` (independent from
  `plugins/opencode`, so plugin versions can diverge per agent); a `.agentstore-agent` marker
  inside each plugin dir stamps the memory `source` field;
- Only three keys are merged into `~/.config/zhanlu/zhanlu.json` (`plugin` / `mcp.agentstore` /
  `share:"disabled"`); your existing `permission` rules are never touched;
- Uninstall reverses the zl merge the same way it does for OpenCode.

**zl's native memory (kmem) and the handover contract.** zl ships a built-in memory subsystem
(kmem) that distills sessions into per-project markdown under
`~/.local/share/zhanlu/memory/<project>-<hash>/`. With AgentStore managing your zl memory, both
systems would double-distill every conversation — double LLM cost, two diverging memory stores.
So AgentStore applies the following contract (pland #37 "Plan B"):

- `agentstore setup --agent zl --write` (or `agentstore kmem disable`) **disables kmem** in every
  known project (`enabled/autoInject/autoConsolidate → false` in each `state.json`), after backing
  up the original values to `~/.agentstore/kmem-disabled.json`;
- **Your raw zl sessions are never touched** — they live in `zhanlu.db` as before; only the
  distillation layer is paused;
- `agentstore uninstall` **restores kmem** from the backup — the three managed toggles return
  to their pre-AgentStore values (live stats keep evolving by design; projects whose memory
  dir was deleted are left to zl's own re-scaffolding, which is the native default anyway).
  Transparent removal, symmetric with OpenCode (where the plugin is purely additive and
  removal simply returns to the no-memory default);
- Inspect anytime with `agentstore kmem status`; restore manually with `agentstore kmem enable`.

After `setup --write`, **restart any running zl/OpenCode** so the freshly written
`.agentstore-agent` marker takes effect (the plugin reads it once at load time).

**Backup/Restore for both agents.** `agentstore backup` and `agentstore restore` work
identically for opencode and zl. The sync service polls both agent serves (configured via
`sync.targets` in config.yaml), and restore auto-detects the source agent from the backup
metadata — zl sessions are imported with `zl import`, opencode sessions with `opencode import`.
Sessions from the plugin capture path (real-time memory hooks) also appear in
`agentstore session list` alongside backup-path sessions.

⚠️ **New projects re-activate kmem**: zl has no global memory switch (verified in its binary), so
the first time you use zl in a _new_ project it scaffolds a fresh, enabled kmem state there.
Re-run `agentstore kmem disable` (or `agentstore setup --agent zl --write`) to cover it — the
operation is idempotent and only ever backs up the _first_ seen original state.

### Shape 4 — codex CLI on the same memory pool

**codex** joins the same shared pool (user-keyed memories, project-resolved `app_id`) through its
own setup path — `--agent all` covers opencode+zl only; codex is always explicit. Like the opencode
path, `--write` also installs the auto-start service (same credential-gated semantics), so codex
users need just one command:

```bash
agentstore setup --agent codex --write --port auto  # codex integration + auto-start service
```

What it writes (all reversed by `agentstore uninstall`; originals backed up under
`~/.agentstore/backups/`):

- `~/.codex/config.toml`: an `[mcp_servers.agentstore]` entry pointing at
  `http://127.0.0.1:<port>/mcp/` — the port follows `~/.agentstore/agentstore.port`, so MCP and
  the service never drift (doctor's "MCP URL consistency" check verifies this);
- codex's **native memories are disabled** (`[memories] generate_memories=false, use_memories=false`) — the same
  anti-double-distillation contract as zl's kmem handover (Shape 3);
- `~/.codex/AGENTS.md`: a managed memory-usage section between `<!-- agentstore:begin -->` /
  `<!-- agentstore:end -->` markers — only that block is ever rewritten, your own instructions
  outside the markers are untouched;
- a session_start hook (`~/.agentstore/codex-session-start-hook.sh`, with `trusted_hash`
  precomputed in config.toml) so new codex sessions surface relevant memories from the pool.

`agentstore doctor` validates the whole codex chain (binary, config.toml parse, MCP URL match,
native memories off, sessions dir, AGENTS.md managed section, hook script + trusted hash). If an
OpenCode-only setup leaves Codex warnings such as `config.toml has 9529, actual service at 8081` or
`session_start hook script: missing`, run `agentstore setup --agent codex --write --port auto` to align
the MCP port and install the hook. If you do not use Codex, these warnings do not affect OpenCode.

## 8. Vector Backend & Embedding Model Migration

The four `agentstore migrate` subcommands cover three operations: **switching vector backends** (vectors + verify), **switching embedding models** (reembed), and **ops recovery** (clear).

### Source/Target Capability Matrix

| Backend              | As source | As target | Target options                                                                                                       |
| -------------------- | :-------: | :-------: | -------------------------------------------------------------------------------------------------------------------- |
| `lancedb_s3`         |    ✅     |    ✅     | `--s3-uri s3://bucket/prefix/` (endpoint/credentials default to `storage.s3`, overridable via `--endpoint/--region`) |
| `mobilecloud`        |    ✅     |    ✅     | `--bucket <bucket-name>` (credentials via `VECTOR_ACCESS_KEY/VECTOR_SECRET_KEY` in exports)                          |
| `s3_vectors`         |    ❌     |    ✅     | Same as mobilecloud (AWS credentials via the IAM default chain, no exports needed)                                   |
| `aliyun_oss_vectors` |    ❌     |    ✅     | Same as mobilecloud                                                                                                  |

**The source is always the provider configured in `config.yaml`** — migration means "moving out of the backend you currently use", not arbitrary backend-to-backend transfers. `s3_vectors` and `aliyun_oss_vectors` have no full-enumeration surface (the mem0 built-in classes lack `list_with_vectors`), so they are **target-only**.

### Switching Vector Backends (vectors + verify)

```bash
# 1. Dry-run preview (writes nothing; bad target config, dimension mismatch, or an unreadable source fails at this stage)
agentstore migrate vectors --to mobilecloud --bucket my-vectors
# 2. Execute: target config check → identity hard-check → lock+grace → full copy → coarse verify → tombstone+audit → unlock
agentstore migrate vectors --to mobilecloud --bucket my-vectors --write
# 3. Independent read-only verify (repeatable; exit code 0=pass 1=fail)
agentstore migrate verify --to mobilecloud --bucket my-vectors --level full
# 4. Update the vector_store section of config.yaml as prompted and restart the service
```

- **Migration lock**: while running, all memory writes are refused with HTTP 409 ("migration in progress"). The lock carries a 30-minute TTL, so a crashed process cannot deadlock writes forever.
- **Tombstone**: after completion, writes from the old config are refused with 409 ("stale config"), preventing dual-writes to both backends. The tombstone matches by **location identity** — after migrating to a new `s3_uri` under the same provider, the new location writes normally; only the old location is refused.
- **Dimension hard-check**: if the source vector dimension doesn't match the current embedder, the migration is refused outright (incompatible semantic spaces require a rebuild, not a copy).

### Switching Embedding Models (reembed)

After a same-dimension model switch (e.g. gte-large → the multilingual default `intfloat/multilingual-e5-large`), recompute every vector **in place** with the new model — ids/payload/refs/created_at are preserved; each record is re-embedded from its payload text and overwritten by id.

```bash
# Full workflow: edit config → stop service → re-embed → start service
vi ~/.agentstore/config.yaml               # change embedder.config.model
agentstore stop                            # or systemctl --user stop agentstore
agentstore migrate reembed                 # dry-run preview (count / old→new model / dims)
agentstore migrate reembed --write         # execute the in-place re-embed
agentstore start                           # or systemctl --user start agentstore
```

- **The service must be stopped first**: the command probes liveness on startup and **refuses outright** if the service is running (exit 1, dry-run included) — a running service still holds the old embedder and would keep writing old-model vectors after the re-embed; in-place updates also have no migration-lock protection, so concurrent writes are unsafe.
- **Same dimension only**: if the new model's dimension differs from the existing vectors, the command errors out (the lancedb table schema is fixed) — a dimension change means rebuilding from scratch (re-import/re-consolidate), not re-embedding.
- **Idempotent**: skipped automatically when `_meta.json` already records the current model; `--force` re-runs anyway (e.g. rebuilding a damaged index); interrupted runs can be re-run (updates overwrite by id).
- The identity metadata lives in `_meta.json` (for `lancedb_s3` it follows the `s3_uri` prefix; for vector-bucket backends it sits under `vectors/` in the storage area), read and written compatibly across both old and new formats.
- Re-embedding also requires the current backend to have a full-enumeration surface (`lancedb_s3`/`mobilecloud`); a first-time model needs network access to download its weights (fastembed downloads once; for offline use, pre-copy the cache — see FAQ).

### Ops Recovery (clear)

```bash
agentstore migrate clear --lock      # crash-leftover lock causing persistent 409s
agentstore migrate clear --tombstone # rolling back / rebuilding at the same location
```

⚠️ Make sure **no migration is in progress** before clearing — removing a live lock lets two migrations corrupt the target concurrently; removing a live tombstone lets old-config clients keep writing to the abandoned backend.

## 9. Cost Management

Every LLM call AgentStore makes on your behalf is accounted as **chat tokens** (prompt + completion):

| Path                        | Scope        | When it burns tokens                                      |
| --------------------------- | ------------ | --------------------------------------------------------- |
| `mem add` / OpenCode plugin | `mem0_infer` | Memory inference on each captured message batch           |
| `import opencode`           | `mem0_infer` | Same inference, replayed over historical sessions         |
| Batch tagging               | `tags`       | One call per add/import batch (topic tags)                |
| Consolidation               | `episodes`   | Per session transcript (per chunk for very long sessions) |
| Consolidation               | `rules`      | Per qualifying episode cluster                            |
| Consolidation               | `directives` | Per qualifying auto-capture cluster                       |
| Consolidation               | `tasks`      | Per interrupted session checkpoint                        |
| Consolidation               | `profiles`   | Per entity persona page (experimental, default off)       |

**Embedding calls are not counted** (different pricing, no chat tokens). Usage is stored per-device in `usage/state.json` inside your bucket (UTC days, 31-day retention, flushed every 60s) — multi-device totals are summed.

```bash
agentstore usage              # today by scope + budget status
agentstore usage --days 14    # with daily history
curl localhost:8080/usage     # same as JSON (GET /usage)
```

### Daily budget

```yaml
# config.yaml — top-level section (do NOT put under llm:, which mem0 consumes wholesale)
budget:
  daily_token_limit: 2000000 # tokens/day, UTC; 0 = unlimited (default)
  llm_calls_per_minute_limit: 60 # sliding 60s call cap across all sessions; 0 = unlimited
  llm_calls_per_session_per_minute_limit: 10 # sliding 60s call cap per memory session; 0 = unlimited
```

When the day's total reaches the limit, **new LLM calls are blocked until UTC midnight**, degrading gracefully per path — nothing errors, nothing is lost:

- **Consolidation** skips the whole round (or aborts mid-round); sessions stay pending and resume automatically the next day — no retry budget burned.
- **`mem add` / plugin capture** falls back to storing the **raw session only** (`memories_created: 0`, `budget_exceeded: true` in the response); consolidation can still refine it later.
- **`import docs`** stops mid-document; re-running the import resumes from where it stopped (chunk-level idempotency).
- **Batch tagging** is skipped silently (existing degradation behavior).

The budget is a **soft limit**: counters flush every 60s and multi-device pools merge asynchronously, so a burst can overshoot slightly before the gate engages.

The per-minute call limits use an in-process sliding 60s window (global and per `session_id`) and are checked before every LLM call. A call that is allowed consumes a slot even if the provider call later fails; over-limit calls raise the same `BudgetExceeded` degradation path as the daily cap (nothing is lost) and become available again as the window slides. `agentstore usage` reports the current global window under `LLM rate:`.

### Daily S3 budget

```yaml
budget:
  daily_s3_ops_limit: 30000 # S3 operations/day across all devices, UTC; 0 = unlimited
  daily_s3_bytes_limit: 3221225472 # payload bytes/day across all devices (3 GiB); 0 = unlimited
```

This is a bill guard for automatic background work, not a hard wall on interactive memory:

- **Paused at the limit:** automatic session backup and automatic consolidation rounds. Work stops at the next target/directory/session (or round phase) boundary; in-flight work finishes, and the next UTC day resumes automatically.
- **Always allowed:** `mem add`, plugin capture, search/get, artifact upload/download, and manual commands (`agentstore backup`, `agentstore consolidate trigger/retry/gc`). Manual commands print an over-limit warning.
- Counters are all-device totals from the same `usage/state.json` S3 metrics; `agentstore usage` shows the quota and `agentstore usage --s3` shows per-scope detail (`sync` is now separate from `memory`).
- Also soft/approximate: counters flush every 60s and bytes are AgentStore payload bytes, not the provider invoice (request overhead is excluded).

### Keeping costs down

- **Per-session inference checkpoint** (always on, `recall/{uid}/{sid}/.add_checkpoint.json`). Current callers
  (plugin auto-capture, `mem add`, importer) already send only their new messages, so the steady-state token cost
  is unchanged; the checkpoint's value is **idempotency**: a retried write whose messages are already stored is
  skipped entirely (no LLM call, no duplicate distillation), and verbatim (`infer=false`) writes advance the
  checkpoint so artifact events / remember-flow messages are never re-distilled by a later inferred write on the
  same session. Cost: one extra S3 read/write per call (~15-30ms); checkpoint loss degrades to the legacy
  send-the-batch behavior (never data loss).
- `consolidation.batch_size` (default 2) — sessions refined per idle window; the main throttle.
- `consolidation.idle_seconds` (default 600) — how quiet it must be before a round fires.
- `consolidation.max_tokens` (default 16384) — per-call completion cap; reasoning models need headroom, lower it for plain chat models.
- `consolidation.rules.max_per_window` (default 2) — rule generalizations per window.
- `import docs` defaults to `verbatim` (zero LLM); only `--infer` pays inference.
- Plugin auto-capture batches messages before inference — fewer, larger calls instead of one per message.

## 10. FAQ

- **`embedder configured as fastembed but current installation does not include it`** — pip track: `uv tool install 'agentstore[fastembed]'` (release-package `install.sh` already includes it); portable package: it is bundled; or switch `embedder.provider` to your own embedder service.
- **`Could not load model` on first fastembed start** — run `agentstore embedder prefetch` (idempotent, ~2.3 GB into `~/.cache/agentstore-fastembed`). For a custom cache, pass `--cache-dir` or set `env.FASTEMBED_CACHE_PATH`. huggingface.co unreachable? set `env.HF_ENDPOINT: https://hf-mirror.com`; the command falls back to ModelScope when needed. Fully offline? pre-copy the cache and use `agentstore embedder prefetch --offline` to verify it.
- **`HTTP 502: LLM extraction failed: Error code: 400` with ecloud `moma/kimi-k3.1-pro`** — this gateway rejects any explicit `temperature` or `top_p` (even `1`). Set `llm.config.is_reasoning_model: true` so mem0 omits sampling parameters, then run `systemctl --user restart agentstore`.
- **NoSuchBucket at startup** — Create the bucket first, or check spelling in both `storage.s3.bucket` and `vector_store.lancedb_s3.s3_uri`.
- **MCP panel shows `ECONNREFUSED`** — MCP URL port drift: `agentstore start` self-heals by rewriting opencode.json; or `agentstore setup --write` and restart opencode.
- **Switching embedding models / vector backends, or recovering from an interrupted migration** — see §7 "Vector Backend & Embedding Model Migration".
- **Memories missing on a new machine** — Three must match: bucket AK/SK, `identity.user_id`, embedder model.
- **Behind a SOCKS5 proxy** — Supported out of the box.
- **`status` says not running but it is** — Expected under systemd: use `systemctl --user status agentstore`.
- **Disable session backup** — `sync.enabled: false` in config.yaml.
- **MinIO reports low disk / writes start failing (502) while buckets look small** — failed PUTs leave staged parts in `<minio-data>/.minio.sys/tmp` (observed 14-16 GB after upstream storms; deleting bucket objects does NOT free them). Clean with `find <minio-data>/.minio.sys/tmp -type f -mmin +120 -delete` (MinIO auto-GCs after ~24 h; run sooner during incidents, with writers quiesced). Also check vector-store manifest growth: `lancedb_s3` self-optimizes every `optimize_every_commits` (default 50). `agentstore storage cleanup` previews reclaimable old-version/unverified S3 space by default (metadata-only, no changes); after stopping the service and all other writers, `agentstore storage cleanup --force` executes LanceDB native `optimize(cleanup_older_than=0, delete_unverified=True)` (safe with no concurrent readers/writers, irreversible for old versions).
- **More than ~10000 memories and `mem list` looks truncated** — Raise `memory.list_top_k` in config.yaml (default 10000), or page through with `mem list --size 50 --page N`.

## 11. Command Cheatsheet

```bash
# service
agentstore start|stop|restart|status|logs|doctor|version
agentstore usage [--days N] [--s3]               # token/S3 usage & budgets (see §8)
agentstore service install|uninstall
agentstore embedder prefetch [--check|--offline] [--cache-dir PATH]
agentstore storage cleanup [--target vectors] [--force]              # preview / execute LanceDB old-version cleanup
agentstore setup --write [--port auto|--port <p>] [--prefetch]
# memories / knowledge / artifacts
agentstore mem add|search|list|get|delete|clear|tag
agentstore import docs <path> [--infer] [--write] | knowledge list|get
agentstore import opencode -d <project-dir>|--all-projects [--write]
agentstore art save|get|list|update|delete
# sessions
agentstore backup                              # back up sessions to S3 (all projects with directory: auto)
agentstore session list [--all] | show|replay|delete <id> [--truncate N]
agentstore restore <id>|--all
# consolidation & migration
agentstore consolidate status|trigger [--no-wait]|retry [-s <id>] [--force]
agentstore migrate vectors --to <backend> [--s3-uri|--bucket ...] [--write] | migrate verify [--level coarse|full] | migrate reembed [--write] | migrate clear [--lock] [--tombstone]
# install / uninstall
agentstore setup [--write] [--agent opencode|zl|codex|all] | uninstall [--write] [--purge]
agentstore kmem status|disable|enable     # zl native memory handover (see Shape 3)
```

More: `agentstore <command> --help`.

## Appendix A: Complete Configuration Example

Copy this example to `~/.agentstore/config.yaml`, replace the placeholder credentials, and adjust the
endpoint, bucket, and models for your environment. If you rename the bucket, update both
`storage.s3.bucket` and `vector_store.lancedb_s3.s3_uri`. Keep the same `identity.user_id` on every
device that shares the memory pool. See the [configuration reference](conf.md) for every
supported option and its default.

```yaml
identity:
  user_id: default

sync:
  enabled: false
  directory: auto
  interval_seconds: 30
  targets:
    - url: http://127.0.0.1:4096
      agent: opencode

storage:
  backend: s3
  s3:
    endpoint_url: https://eos-jinan-1.cmecloud.cn # <= change to your endpoint (use the pool-specific domain, not the aggregate one)
    bucket: agentstore-work # <= change to your bucket name
    region: jinan1
    access_key: AAAAKKKKK
    secret_key: SSSKKKKK

artifacts:
  max_size_mb: 5120 # per-artifact MiB limit; 5120 MiB = S3 single-PUT hard cap; oversized writes are rejected

plugins:
  agentstore:
    capture_every: 10
    global_search: true
    default_scope: project
    compaction_min_interval_seconds: 1800
    auto_recall_min_interval_seconds: 60
    artifact_capture: true
    artifact_ignore_paths: []
    # opencode:       # OpenCode-only overrides
    #   artifact_capture: false
    # zl:             # zl-only overrides
    #   capture_every: 5

vector_store:
  provider: lancedb_s3
  lancedb_s3:
    s3_uri: s3://agentstore-work/vectors/

env:
  HF_HUB_OFFLINE: "0" # set "1" for offline/intranet use with a pre-seeded model cache
  HF_ENDPOINT: https://hf-mirror.com # optional mirror; unreachable huggingface.co can fall back to ModelScope
  MEM0_TELEMETRY: "false" # mem0 telemetry is off by default; "true" sends anonymous usage and system-fingerprint events to PostHog

llm:
  provider: openai
  config:
    model: moma/kimi-k3.1-pro
    openai_base_url: https://ecloud.10086.cn/api/query/aigateway
    api_key: KKKKKKKKK
    # ecloud's kimi-k3.1-pro rejects any temperature/top_p (including 1);
    # reasoning mode makes mem0 omit sampling parameters.
    is_reasoning_model: true
    max_tokens: 8192

budget:
  daily_token_limit: 0 # 0 = unlimited (default); e.g. 2000000 caps a day at 2M tokens
  llm_calls_per_minute_limit: 60 # sliding 60s LLM call cap (all AgentStore paths); 0 = unlimited
  llm_calls_per_session_per_minute_limit: 10 # sliding 60s LLM call cap per memory session; 0 = unlimited
  daily_s3_ops_limit: 30000 # S3 ops/day across all devices (UTC); 0 = unlimited
  daily_s3_bytes_limit: 3221225472 # S3 payload bytes/day across all devices (3 GiB); 0 = unlimited

redaction:
  enabled: false

embedder:
  provider: fastembed
  config:
    model: intfloat/multilingual-e5-large
```

With this example's `fastembed` embedder, run `agentstore embedder prefetch` before `setup`. Keep
credentials out of source control. After changing the configuration, restart the service with
`systemctl --user restart agentstore` (or the equivalent launchd command on macOS).
