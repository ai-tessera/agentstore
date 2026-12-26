# Changelog

This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [SemVer](https://semver.org/).

## [Unreleased]

### Added

- OpenCode plugin: Chinese explicit-memory cues plus a standing preference-capture policy.
- `GET /v1/entities/`: mem0-compatible `AllUsers` envelope with optional pagination.
- `agentstore embedder prefetch`: cached/offline-aware fastembed weight download; no-op for custom embedders.
- `setup --port auto`: free-port selection with dynamic MCP URL and service-port synchronization.
- `setup` waits for `/health` before reporting readiness; doctor checks fastembed cache completeness.

### Fixed

- OpenCode non-interactive retrieval: short Chinese questions now search memories even when the project count is zero.
- Explicit `scope="global"` memory operations no longer require changing the persisted default scope first.
- Scoped `delete_all_memories` (project/session/agent) now honors filters instead of wiping the whole user; session deletes also match auto-captured `session_id` rows.
- Auto-capture buffers flush on `session.idle`, and flush failures are logged.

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
