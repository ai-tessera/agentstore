# AgentStore REST API Reference

> Version 0.0.3. Prefer the **interactive Swagger UI** at `http://127.0.0.1:8080/docs`
> (assets vendored into the package — works with no CDN/internet access);
> raw schema at `/openapi.json` (importable into Apifox/Postman).

## 1. Basics

| Item                  | Value                                                                            |
| --------------------- | -------------------------------------------------------------------------------- |
| Base URL              | `http://127.0.0.1:8080` (default port; `agentstore status` shows the actual one) |
| Auth                  | None — loopback-only by design. Never expose the port to a LAN without a gateway |
| Remote browser access | `ssh -L 8080:127.0.0.1:8080 <host>` (VS Code Remote auto-forwards)               |
| Writes                | **Synchronous** — a `200` from an add/import means the data is already persisted |
| Health                | `GET /health` → `{"status":"ok","service":"agentstore","version":"0.0.3"}`       |
| mem0 SDK probe        | `GET /v1/ping/` → `{"status":"ok", ...}`                                         |
| MCP                   | Streamable HTTP mounted at `/mcp` (10 tools, see §6)                             |

## 2. Error model

All errors are JSON `{"detail": "..."}` — never a bare 500 HTML page.

| Code | Meaning                                                            |
| ---- | ------------------------------------------------------------------ |
| 400  | Bad request (invalid args, undecodable base64, malformed filters)  |
| 404  | Resource not found (memory / artifact / knowledge doc)             |
| 409  | Migration gate refuses writes (lock or tombstone active)           |
| 422  | Missing/invalid required body or query field (FastAPI validation)  |
| 500  | Internal storage/vector failure not mapped to a more specific code |
| 502  | Upstream LLM gateway failure on an infer write                     |
| 503  | Sync or consolidation service not running (disabled in config)     |

Session reads/deletes are idempotent: an unknown session returns `200` with an empty
message/episode list (or a zero-count delete result), not `404`.

## 3. Endpoint map

**Mem0 platform compatibility (v3/v1): memories, entities, events**

| Method & path                    | Purpose                                                                                           |
| -------------------------------- | ------------------------------------------------------------------------------------------------- |
| `POST /v3/memories/add/`         | Write conversation messages + distill memories (see §4.1)                                         |
| `POST /v3/memories/search/`      | Hybrid semantic search (see §4.2)                                                                 |
| `POST /v3/memories/`             | List memories — **POST, not GET** (mem0 quirk; `page`/`page_size` optional)                       |
| `GET /v1/memories/{id}/`         | Get one memory                                                                                    |
| `PUT /v1/memories/{id}/`         | Update text/metadata (`{"text": ...}` or `{"data": ...}`)                                         |
| `DELETE /v1/memories/{id}/`      | Delete one memory                                                                                 |
| `DELETE /v1/memories/?user_id=`  | Delete all user memories; `app_id`/`run_id`/`agent_id` narrow the scope (see §4.5)                |
| `GET /v1/memories/{id}/history/` | Change history of a memory                                                                        |
| `GET /v1/event/{event_id}/`      | Async-event stub — always `{"status":"completed"}` (writes are sync)                              |
| `GET /v1/entities/`              | Mem0 `AllUsers` envelope: `count` + `{type,name,totalMemories}` rows; `page`/`page_size` optional |

**Sessions (AgentStore extensions)**

| Method & path                           | Purpose                                                  |
| --------------------------------------- | -------------------------------------------------------- |
| `POST /sessions/{sid}/messages`         | Save raw session messages (importer path; see §4.3)      |
| `GET /sessions/{sid}?user_id=`          | Full message timeline                                    |
| `GET /sessions/{sid}/episodes?user_id=` | Episodes distilled from the session (replay data source) |
| `GET /sessions?user_id=`                | List sessions                                            |
| `DELETE /sessions/{sid}?user_id=`       | Delete session + cascade (memories/objects/cursors)      |

**Artifacts / Knowledge / Backup / Governance**

| Method & path                                              | Purpose                                                                                                                                                                                            |
| ---------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /artifacts`                                          | Save artifact (`content` text **or** `content_base64` binary; optional `filename`/`description`/`tags`; for LLM/MCP tool compat)                                                                   |
| `POST /artifacts/upload`                                   | Multipart upload (raw bytes → S3, no base64 bloat; `file` + `session_id` required; stores original filename; optional `tags`)                                                                      |
| `GET /artifacts/{id}`                                      | Get artifact metadata + content (O(1) index-pointer resolution)                                                                                                                                    |
| `PATCH /artifacts/{id}`                                    | Update metadata only (`filename`/`description`/`tags`; omitted fields unchanged; content immutable)                                                                                                |
| `GET /artifacts/{id}/content`                              | Get raw bytes (Content-Type from extension; returns text/* image/* application/* etc.)                                                                                                             |
| `DELETE /artifacts/{id}`                                   | Delete artifact + _index pointer (explicit; does NOT cascade from delete_session)                                                                                                                  |
| `GET /artifacts?user_id=[&session_id=][&page=&page_size=]` | List artifact metadata only; pass `page_size` to enable pagination (`page` defaults to 1)                                                                                                          |
| `POST /knowledge/docs`                                     | Import a knowledge doc (see §4.4)                                                                                                                                                                  |
| `GET /knowledge/docs?user_id=`                             | List imported docs                                                                                                                                                                                 |
| `GET /knowledge/docs/content?source=&user_id=`             | Fetch doc original text (pdf → extracted text)                                                                                                                                                     |
| `POST /backups`                                            | Trigger one backup poll round (`agentstore backup` calls this)                                                                                                                                     |
| `GET /backups`                                             | List sessions backed up in S3                                                                                                                                                                      |
| `GET /backups/{sid}`                                       | Download session `export.json` (opencode-import compatible; includes `project_id`)                                                                                                                 |
| `POST /sessions/restore`                                   | Restore a session (projectID matching + path remapping + message-count guard)                                                                                                                      |
| `POST /consolidate/trigger`                                | Trigger a consolidation round asynchronously (returns `started` immediately; duplicate trigger while running returns `started=false` + current progress)                                           |
| `GET /consolidate/status`                                  | Pending/consolidated/failed counts, next-run estimate, live round progress (`running`), last trigger source (`last_trigger`)                                                                       |
| `POST /consolidate/retry`                                  | Reset permanently failed sessions for re-pickup (body: `session_ids` optional list, `immediate` also fires a round asynchronously — response `triggered`; poll `/consolidate/status` for progress) |
| `POST /consolidate/gc`                                     | Garbage-collect state zombie entries (superseded rules / dangling `rule_id` 404 / orphan task cards); body: `dry_run` (default `true` — report only, `false` to persist)                           |
| `GET /tasks/active[?scene=<project-path>]`                 | In-progress task cards (plugin injects by cwd)                                                                                                                                                     |
| `GET /usage[?days=7]`                                      | Token usage & budget status (F14): today's prompt/completion/total by scope, `limit` + `exceeded`, daily history (UTC, all devices summed)                                                         |

## 4. Core endpoints in detail

### 4.1 `POST /v3/memories/add/` — write + distill

```json
{
  "messages": [{ "role": "user", "content": "..." }],
  "user_id": "hehe",
  "session_id": "ses_xxx", // optional; omit → grouped into daily session manual-adds-{YYYYMMDD}-{device_id} (see pitfall ①)
  "infer": true, // false = verbatim store, zero LLM cost
  "tags": ["网络代理"], // manual tags win over auto-suggested ones
  "metadata": { "session_id": "...", "type": "memory", "source": "..." },
  "timestamp": 1762200000 // epoch secs; anchors relative dates — see pitfall ②
}
```

→ `200`: `{"results": [...], "memories_created": N, "duplicates_removed": M, "session_id": "...", "session_path": "..."}`

```bash
curl -s http://127.0.0.1:8080/v3/memories/add/ -H 'Content-Type: application/json' -d '{
  "messages": [{"role":"user","content":"生产桶是 example-bucket"}],
  "user_id": "hehe", "infer": false, "tags": ["运维"]
}'
```

### 4.2 `POST /v3/memories/search/` — hybrid retrieval

```json
{ "query": "生产桶在哪", "user_id": "hehe", "top_k": 10, "filters": { "AND": [{ "tags": "运维" }] } }
```

→ `{"results": [{"id","memory","score","metadata",...}], "total": N}`.
`score` is the **mem0 hybrid score** in [0,1] (semantic + sigmoid-normalized BM25) —
not raw cosine; see pitfall ⑤.

### 4.3 `POST /sessions/{sid}/messages` — raw session save

```json
{
  "user_id": "hehe",
  "messages": [...],
  "infer": false,
  "session_created_at": 1762000000,   // optional: source-side real times, so
  "session_updated_at": 1762100000    // import time is not recorded as session time
}
```

### 4.4 `POST /knowledge/docs` — RAG doc import

```json
{ "source": "guide.md", "user_id": "hehe", "content": "...", "infer": false, "tags": ["agent"], "dry_run": false }
```

`content` (md/txt) **or** `content_base64` (pdf) — exactly one required.
Idempotent by content hash: re-run skips unchanged chunks; **any content change = a
brand-new document version** (old version kept).

### 4.5 `DELETE /v1/memories/` — scoped bulk delete

`user_id` is required. With no other parameters this is a user-wide wipe (mem0
`deleteAll` compatibility). `app_id`, `run_id`, and `agent_id` are optional and
AND together: a project delete leaves global memories and other projects intact,
and a session delete uses `app_id` + `run_id`. `run_id` also matches
`metadata.session_id`, so auto-captured session rows written before run IDs were
stored are still deleted. Rows missing a requested key do not match.

```bash
curl -X DELETE 'http://127.0.0.1:8080/v1/memories/?user_id=hehe&app_id=my-repo'
curl -X DELETE 'http://127.0.0.1:8080/v1/memories/?user_id=hehe&app_id=my-repo&run_id=ses_123'
```

## 5. Pitfalls

1. **`session_id` lives in `metadata` for mem0 SDK callers** — the mem0 SDK has no
   top-level `session_id`, so the plugin sends it inside `metadata`. The server
   falls back to `metadata.session_id` when the top-level field is absent. Send
   the top-level field when you can.
2. **`timestamp` anchors relative dates** — "yesterday/last week" in messages are
   interpreted against `timestamp`, not wall-clock. Required when replaying
   historical sessions or running benchmarks.
3. **List is `POST /v3/memories/`, not GET** (mem0 v3 compatibility).
4. **Pagination**: `POST /v3/memories/` without `page`/`page_size` returns
   everything (up to `memory.list_top_k`, default 10000); pass both for paged
   responses `{"count","page","page_size","results"}`. Both params are accepted
   from the JSON body **and** URL query params (`?page=1&page_size=20`, which is
   how the mem0ai JS SDK and the mem0 Python client send them; query params take
   precedence when both are present). Paged responses are served store-side when
   the backend supports it (lancedb_s3) and return **store-native order** (no
   `created_at` sort); the non-paged path keeps the legacy ascending sort.
5. **Search scores are mem0 hybrid scores** — mem0 fuses the semantic score
   with a sigmoid-normalized BM25 keyword leg; profile pages are appended in a
   separate channel and do not compete with facts. Scores are not raw cosine.
   A 0.44 hit can be the right answer; compare relative order, not absolute
   thresholds. Disable the keyword leg via
   `vector_store.lancedb_s3.hybrid: false`.
6. **`GET /v1/event/{id}/` is a stub** that always returns `completed` — writes
   are synchronous, there is no async event queue.
7. **`user_id` is required everywhere** — for search/list it may come from the
   top level **or** from `filters` (incl. `AND`/`OR` nesting); one of the two
   must be present or you get 400.

8. **Sessionless writes group into a daily session** — an add without
   `session_id` lands in `manual-adds-{YYYYMMDD}-{device_id}` (one aggregate
   session per day per machine), not in a fresh single-message session per call. The legacy
   `session-{ts}-{uuid8}` auto sessions are hidden by `session list` unless
   `--all` is passed. Consolidation never picks up either kind (its candidate
   set comes solely from the sync cursor).

## 6. MCP tools (`/mcp`)

Universal surface for any MCP client (Claude Code etc.). Currently exposes **10 tools** (not a full REST mirror).

### Tool list

| Tool                                                | Purpose                                          |
| --------------------------------------------------- | ------------------------------------------------ |
| `add_memory`                                        | Save messages + distill to memory                |
| `search_memory`                                     | Semantic search over long-term memory            |
| `get_memory` / `delete_memory` / `get_all_memories` | Single-read / delete / list                      |
| `save_artifact`                                     | Save artifact (code/doc/image) to object storage |
| `get_artifact`                                      | Retrieve artifact content by ID (text/binary)    |
| `list_artifacts`                                    | List all artifacts for a user or session         |
| `get_session_history`                               | Full message history of a session                |
| `get_knowledge_doc`                                 | Retrieve imported knowledge doc by source name   |

### Selection rationale

The MCP surface is the set of tools an agent invokes **on-demand during conversation**. Each tool schema costs ~100–300 tokens of persistent LLM context. Tools are chosen by:

1. **Minimal-complete surface**: Only agent-relevant operations, not operator/maintenance endpoints. Backups, restore, consolidation, migration, and health checks stay CLI/REST only.
2. **Push-pull complement**: Information already injected by the plugin (memory counts, rules, task cards) does not need a pull tool. E.g. `tasks/active` is push-injected on first message.
3. **Symmetric closed loop**: Every resource domain must close its read-after-write path. Artifacts have `save` → `get + list` (read path); knowledge has import → `get_knowledge_doc` (retrieve originals).
4. **Search-substitutable endpoints are omitted**: `list_sessions` and `get_session_episodes` content is distilled by consolidation into searchable memories — `search_memory` answers "what did we do last time" without dedicated listing.
5. **No dangerous operations**: Irreversible actions (wipe-all memories, cascade-delete sessions) never appear as MCP tools.

### Excluded endpoints

| Endpoint not exposed    | Reason                                                                    |
| ----------------------- | ------------------------------------------------------------------------- |
| `PUT /v1/memories/{id}` | delete+add is equivalent                                                  |
| `DELETE /v1/memories/`  | Bulk/wipe — too dangerous for agent surface                               |
| `/sessions` list/delete | Cascade delete is irreversible; cross-session knowledge covered by search |
| `/consolidate/*`        | Operator trigger/monitoring, CLI only                                     |
| `/backups/* /restore`   | Backup/restore is admin operation                                         |
| `/tasks/active`         | Plugin injects task cards on first message (push)                         |
| `/health /docs /ping`   | Infrastructure endpoints                                                  |

> `/redoc` is disabled (its assets are CDN-only). Use `/docs`.
