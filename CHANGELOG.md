# Changelog

This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [SemVer](https://semver.org/).

## [Unreleased]

### Added

- Artifact metadata (`filename`, `description`, `tags`, `updated_at`), original-filename capture for multipart/CLI/MCP/OpenCode uploads, `PATCH /artifacts/{artifact_id}`, and `agentstore art update`.
- Metadata-only `GET /artifacts` and `agentstore art list` pagination (`page`/`page_size`, `--page`/`--size`), with best-effort filename recovery for legacy `_index` entries.
- OpenCode/zl plugin settings under `plugins.agentstore` in `~/.agentstore/config.yaml`, with per-host `opencode`/`zl` overrides, `~/.agentstore/.mem0/settings.json` plus legacy `~/.mem0/settings.json` per-key fallback, and configurable `artifact_extensions`.
- Unified mem0 local state under `~/.agentstore/.mem0/` (via `MEM0_DIR` bootstrap before import) and mem0 telemetry disabled by default (`MEM0_TELEMETRY=false`, configurable under `env`).

### Changed

- `agentstore art list` shows filename, tags, description, and saved/updated timestamps; `art save` accepts `--tags` and no longer defaults the description to the file path.
- OpenCode/zl plugin runtime settings (`capture_every`, `global_search`, `default_scope`, automatic-operation throttles, and artifact capture) now live in `~/.agentstore/config.yaml` under `plugins.agentstore`; `~/.agentstore/.mem0/settings.json` and legacy `~/.mem0/settings.json` remain per-key fallbacks and artifact plugin options can still adjust artifact settings.
- mem0 `history_db_path` injection removed: `history.db` now follows mem0's default inside `MEM0_DIR` (`~/.agentstore/.mem0/history.db`).
- OpenCode plugin artifact auto-capture now skips files inside other Git repositories, so editing a sibling repo from the current session does not create unexpected artifacts. It can be disabled or narrowed via plugin options (`artifactCapture`, `artifactIgnorePaths`, `artifactExtensions`) or `plugins.agentstore` config (`artifact_capture`, `artifact_ignore_paths`, `artifact_extensions`).

## [0.0.3] - 2026-12-27

### Added

- OpenCode plugin: Chinese explicit-memory cues plus a standing preference-capture policy.
- `GET /v1/entities/`: mem0-compatible `AllUsers` envelope with optional pagination.
- `agentstore embedder prefetch`: cached/offline-aware fastembed weight download; no-op for custom embedders.
- `setup --port auto`: free-port selection with dynamic MCP URL and service-port synchronization.
- `setup` waits for `/health` before reporting readiness; doctor checks fastembed cache completeness.
- LLM call rate limits (`budget.llm_calls_per_minute_limit`, default 60; `budget.llm_calls_per_session_per_minute_limit`, default 10; sliding 60s): excessive calls degrade through the existing `BudgetExceeded` paths, and `/usage` reports `llm_rate_limit`.
- OpenCode plugin automatic-operation throttles: `compaction_min_interval_seconds` (default 1800) caps per-session compaction summary writes and compaction recall searches, while `auto_recall_min_interval_seconds` (default 60) caps automatic prompt/resume/error recall; explicit memory tools are unaffected.
- `agentstore storage cleanup`: dry-run preview of reclaimable LanceDB old-version/unverified S3 objects by default; `--force` executes native `Table.optimize(cleanup_older_than=0, delete_unverified=True)` after refusing while the local service is running.
- Write-path and full LLM-egress redaction (`redaction.enabled`, default off; legacy `consolidation.redaction.enabled` accepted): typed placeholders mask memory writes, metadata, managed cards, knowledge chunks, mem0 refinement/tagging, and consolidation; raw session and knowledge-source evidence objects stay verbatim.

### Changed

- S3 text-state reads (sync cursors, consolidation state, usage state) now validate a per-process HEAD-stat/ETag cache instead of fetching the full object every poll; GET runs only on first read or ETag/size change, while local writes invalidate/update the cache and HEAD remains an S3 request.

### Fixed

- OpenCode non-interactive retrieval: short Chinese questions now search memories even when the project count is zero.
- Explicit `scope="global"` memory operations no longer require changing the persisted default scope first.
- Scoped `delete_all_memories` (project/session/agent) now honors filters instead of wiping the whole user; session deletes also match auto-captured `session_id` rows.
- Auto-capture buffers flush on `session.idle`, and flush failures are logged.
- OpenCode compaction loops no longer emit an identical `session_state` summary and recall search on every compaction for the same session.

## [0.0.2] - 2026-12-20

### Added

- Write-time hash-set dedup replacing periodic full-table sweep (x28 S3 ops reduction).
- Spacy detection guard in portable runtime build (warn-but-continue).

### Changed

- mem0 history_db_path relocated to `~/.agentstore/` state directory.

### Fixed

- `_list_pool_records` enriched shape uncaps dedup and listing paths; episodes now have truncation guard against capped `list_top_k`.
- Session show CLI no longer crashes on special characters in message content (MarkupError).
- Relative-time prefix injected into memory lines in the OpenCode plugin.

### Performance

- Sync cursor hashes split into per-session sidecar files (v2 format migration, x18 size reduction).

## [0.0.1] - 2026-12-06

Initial open-source release.
