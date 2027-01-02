# AgentStore Configuration Reference

This document describes all AgentStore-specific configuration options currently supported in `~/.agentstore/config.yaml`, as well as the mem0 LLM, embedder, and vector backend fields explicitly used by the installer template.

- [Chinese manual: complete configuration example](../../zh/user/manual.md#%E9%99%84%E5%BD%95-a%E5%AE%8C%E6%95%B4%E9%85%8D%E7%BD%AE%E7%A4%BA%E4%BE%8B)
- [English manual: complete configuration example](manual.md#appendix-a-complete-configuration-example)
- Installer template: `agentstore_cli/templates/config.yaml`

> "Code default" means the value AgentStore actually uses when the key is omitted; "template recommendation" means the value the installer writes to a new configuration. The two are not necessarily identical. `llm`, `embedder`, and the normalized `vector_store.<provider>` are passed to mem0. Other provider-specific fields are validated by mem0 and are not part of AgentStore's own configuration schema.

## 1. Configuration Loading and General Rules

### 1.1 Configuration File Location

The API service searches for configuration in the following order:

1. The valid path specified by `AGENTSTORE_CONFIG`;
2. `~/.agentstore/config.yaml`;
3. `./config.yaml` in the current working directory;
4. `tests/test_config.yaml` in the development repository (development/test fallback only).

For normal use, we recommend fixing the location at `~/.agentstore/config.yaml`. Restart the service after making changes, for example:

```bash
systemctl --user restart agentstore
```

### 1.2 Environment Variable Substitution

Any string, list, or dictionary value supports `${VAR_NAME}`:

```yaml
storage:
  s3:
    access_key: ${S3_ACCESS_KEY}
    secret_key: ${S3_SECRET_KEY}
llm:
  config:
    api_key: ${LLM_API_KEY}
```

Undefined environment variables are not replaced with empty strings; the original `${VAR_NAME}` text is preserved. The top-level `env` section is first injected into the process environment through `os.environ.setdefault()`, so existing shell environment variables take precedence. Credential exports for background services also have separate merge logic. We recommend using a single credential source to avoid setting different values in the shell, `~/.agentstore/exports`, and YAML.

### 1.3 Top-Level Configuration Section Overview

| Section         | Required          | Purpose                                                                   |
| --------------- | ----------------- | ------------------------------------------------------------------------- |
| `identity`      | No                | Memory user namespace shared across devices                               |
| `sync`          | No                | OpenCode, zl, and Codex session backups                                   |
| `storage`       | Yes in production | Object storage for raw sessions, knowledge evidence, artifacts, and state |
| `artifacts`     | No                | Maximum size of an individual artifact                                    |
| `plugins`       | No                | OpenCode/zl plugin runtime settings (read by plugins only)                |
| `vector_store`  | Yes               | Vector index backend                                                      |
| `env`           | No                | Inject process environment variables                                      |
| `llm`           | Yes               | mem0 memory extraction model                                              |
| `budget`        | No                | LLM and S3 usage protection                                               |
| `redaction`     | No                | Redaction for memory writes and LLM egress                                |
| `embedder`      | Yes               | Vector generation model                                                   |
| `memory`        | No                | Memory reads, deduplication, and profile retrieval                        |
| `consolidation` | No                | Background episode, rule, task, and profile consolidation                 |

## 2. `identity`

| Option             | Type   | Code default | Description                                                                                                                    |
| ------------------ | ------ | ------------ | ------------------------------------------------------------------------------------------------------------------------------ |
| `identity.user_id` | string | `default`    | All memory reads and writes are normalized to this user namespace. It must remain consistent to share memories across devices. |

## 3. `sync`

### 3.1 Top-Level Fields

| Option                              | Type   |                     Code default | Description                                                                                                                                                                                                                    |
| ----------------------------------- | ------ | -------------------------------: | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `sync.enabled`                      | bool   |                          `false` | Master switch for automatic session backups; a valid target and directory configuration are also required.                                                                                                                     |
| `sync.directory`                    | string | `""`; template recommends `auto` | Default project directory for API targets. `auto` discovers projects through the Agent `/project` API; a single project directory can also be specified.                                                                       |
| `sync.interval_seconds`             | int    |                             `30` | Background polling interval in seconds.                                                                                                                                                                                        |
| `sync.export_quiet_seconds`         | int    |                            `120` | When a later session update is detected, write a full checkpoint if the session has been quiet for at least this many seconds. Set to `0` for the legacy full export on every detected change; unchanged sessions are skipped. |
| `sync.export_max_staleness_seconds` | int    |                           `1800` | When a later session update is detected, write a full checkpoint if the previous snapshot is at least this many seconds old. This is not an independent timer for unchanged sessions.                                          |
| `sync.targets`                      | list   |                            Unset | Multi-target configuration; when non-empty, takes precedence over legacy `sync.opencode_url`.                                                                                                                                  |
| `sync.opencode_url`                 | string |          `http://127.0.0.1:4096` | Address of the legacy single OpenCode target; new configurations should use `sync.targets`.                                                                                                                                    |

### 3.2 Agent API Target

```yaml
sync:
  enabled: true
  directory: auto
  targets:
    - url: http://127.0.0.1:4096
      agent: opencode
    - url: http://127.0.0.1:4097
      agent: zl
      directory: /path/to/project
```

| Field         | Type              | Default                   | Description                                                        |
| ------------- | ----------------- | ------------------------- | ------------------------------------------------------------------ |
| Entire target | string or mapping | None                      | The string form is treated as a URL and uses `agent: opencode`.    |
| `url`         | string            | Required                  | Agent serve API address; a trailing `/` is removed.                |
| `agent`       | string            | `opencode`                | Known specialized types are `opencode` and `zl`.                   |
| `directory`   | string            | Inherits `sync.directory` | Overrides the project directory or `auto` setting for this target. |

### 3.3 Filesystem Target

Used to back up Codex rollout JSONL:

```yaml
sync:
  enabled: true
  targets:
    - type: filesystem
      path: ~/.codex/sessions
      agent: codex
```

| Field       | Type   | Default                                        | Description                                                                                                                                                   |
| ----------- | ------ | ---------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `type`      | string | Required                                       | Must be set to `filesystem` for a filesystem target.                                                                                                          |
| `path`      | string | Required                                       | Root directory recursively scanned for `rollout-*.jsonl`; supports `~`.                                                                                       |
| `agent`     | string | `codex`                                        | `source_agent` written to the sync cursor.                                                                                                                    |
| `directory` | string | Inherits `sync.directory` during normalization | Accepted for filesystem targets but currently ignored by the scanner. The cursor's directory and project metadata come from the rollout's `session_meta.cwd`. |

Files are checked for changes using `(mtime, size)`; after a change, the complete file is uploaded again rather than only its tail.

## 4. `storage`

| Option                    | Type        | Code default                        | Description                                                                        |
| ------------------------- | ----------- | ----------------------------------- | ---------------------------------------------------------------------------------- |
| `storage.backend`         | string      | `local`                             | `s3` or `local`; `s3` is recommended for production.                               |
| `storage.path`            | string      | `./data`                            | Local object storage root directory for the `local` backend; supports `~`.         |
| `storage.s3.endpoint_url` | string/null | `null`                              | Endpoint of the S3-compatible service; can be omitted for AWS as appropriate.      |
| `storage.s3.bucket`       | string      | Internal fallback `agentstore-demo` | Bucket for regular objects; must be explicitly changed in production.              |
| `storage.s3.prefix`       | string      | `""`                                | Optional object key prefix for isolating multiple environments in the same bucket. |
| `storage.s3.region`       | string/null | `null`                              | Region passed to boto3; the EOS example is `jinan1`.                               |
| `storage.s3.access_key`   | string/null | `null`                              | Static AccessKey; when omitted, the boto3 credential chain is used.                |
| `storage.s3.secret_key`   | string/null | `null`                              | Static SecretKey.                                                                  |

`storage.s3.prefix` does not automatically modify the vector backend's `s3_uri`. When using the same bucket to isolate environments, the two settings must be configured separately.

Local trial mode:

```yaml
storage:
  backend: local
  path: ~/.agentstore/data
vector_store:
  provider: qdrant
  qdrant:
    path: ~/.agentstore/qdrant
    collection_name: mem0
    embedding_model_dims: 1024
```

Local mode risks data loss from node or disk failures and should not replace a production bucket.

## 5. `artifacts`

| Option                  | Type | Code default | Description                                                                                                                                                                                  |
| ----------------------- | ---- | -----------: | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `artifacts.max_size_mb` | int  |       `5120` | Hard limit for an individual artifact, converted from MiB to bytes. The default of 5 GiB corresponds to the S3 single-PUT limit; oversized writes raise a validation error and are rejected. |

## 6. `vector_store`

The configuration form is:

```yaml
vector_store:
  provider: lancedb_s3
  lancedb_s3:
    s3_uri: s3://your-bucket/vectors/
```

Supported providers:

| provider             | Purpose                                                                                   | Distance metrics                     |
| -------------------- | ----------------------------------------------------------------------------------------- | ------------------------------------ |
| `lancedb_s3`         | Default; LanceDB tables stored in S3-compatible object storage                            | `cosine`, `euclidean`, `dot_product` |
| `qdrant`             | Local trials/development                                                                  | `cosine`, `euclidean`, `dot`         |
| `s3_vectors`         | AWS S3 Vectors, a built-in mem0 provider                                                  | `cosine`, `euclidean`                |
| `mobilecloud`        | China Mobile Cloud EOS vector buckets                                                     | `cosine`, `euclidean`, `dot_product` |
| `aliyun_oss_vectors` | Aliyun OSS Vectors; currently mock-grade and not validated against the real cloud service | `cosine`, `euclidean`                |

When `storage.s3` is non-empty, `endpoint_url`, `region_name`, `access_key`, and `secret_key` that are not explicitly set in the vector configuration are inherited from `storage.s3`; explicit values in the vector configuration take precedence. If the regular bucket and vector bucket are in different clouds, fully specify the endpoint, region, and credentials in the vector configuration.

When `embedding_model_dims` is omitted, AgentStore automatically infers it from the embedder model; an explicit value takes precedence. After changing the embedder or dimensions, old vector tables cannot be mixed in directly; re-embed using the migration procedure.

### 6.1 `lancedb_s3`

| Option                       | Type        |                                        Default | Description                                                                                                          |
| ---------------------------- | ----------- | ---------------------------------------------: | -------------------------------------------------------------------------------------------------------------------- |
| `s3_uri`                     | string      |                                       Required | `s3://...` address of the LanceDB table.                                                                             |
| `collection_name`            | string      |                                         `mem0` | Collection/table name.                                                                                               |
| `embedding_model_dims`       | int         | Automatically inferred; schema fallback `2560` | Vector dimensions, which must match the embedder output.                                                             |
| `distance_metric`            | string      |                                       `cosine` | Distance metric.                                                                                                     |
| `endpoint_url`               | string/null |                            Inherited or `null` | S3-compatible endpoint.                                                                                              |
| `region_name`                | string/null |                            Inherited or `null` | S3 region.                                                                                                           |
| `access_key` / `secret_key`  | string/null |                            Inherited or `null` | Vector bucket credentials.                                                                                           |
| `embedder_model`             | string/null |                        Automatically populated | Model identity recorded in `_meta.json`; normally does not require manual configuration.                             |
| `hybrid`                     | bool        |                                         `true` | Enables vector + BM25 hybrid retrieval; automatically falls back to pure semantic retrieval when FTS is unavailable. |
| `optimize_every_commits`     | int         |                                           `50` | Runs optimize every N commits; `0` disables periodic optimization.                                                   |
| `optimize_on_open_fragments` | int         |                                           `20` | Optimizes when opening a table only if the fragment count exceeds this threshold; `0` disables this behavior.        |

### 6.2 `mobilecloud`

| Option                      | Type        |                                        Default | Description                                                                      |
| --------------------------- | ----------- | ---------------------------------------------: | -------------------------------------------------------------------------------- |
| `vector_bucket_name`        | string      |                                       Required | China Mobile Cloud vector bucket name.                                           |
| `collection_name`           | string      |                                         `mem0` | Vector index name.                                                               |
| `embedding_model_dims`      | int         | Automatically inferred; schema fallback `2560` | Supports up to 4096 dimensions.                                                  |
| `distance_metric`           | string      |                                       `cosine` | Distance metric.                                                                 |
| `endpoint_url`              | string      |         `http://eos-vectors.jinan.cmecloud.cn` | Vector service endpoint; must be explicitly verified for dual-cloud deployments. |
| `region_name`               | string      |                                       `jinan1` | Service region.                                                                  |
| `access_key` / `secret_key` | string/null |                            Inherited or `null` | China Mobile Cloud credentials.                                                  |

This backend has a topK limit of 30. Metadata accepts strings and string arrays: numbers and booleans are converted to strings, `None` values are dropped, and dictionaries are JSON-encoded. Values beyond the backend's remaining capabilities are handled through degradation.

### 6.3 `aliyun_oss_vectors`

| Option                      | Type        |                                        Default | Description                     |
| --------------------------- | ----------- | ---------------------------------------------: | ------------------------------- |
| `vector_bucket_name`        | string      |                                       Required | Aliyun vector bucket name.      |
| `collection_name`           | string      |                                         `mem0` | Vector index name.              |
| `embedding_model_dims`      | int         | Automatically inferred; schema fallback `2560` | Supports up to 4096 dimensions. |
| `distance_metric`           | string      |                                       `cosine` | Does not support `dot_product`. |
| `endpoint_url`              | string      |                 `oss-cn-hangzhou.aliyuncs.com` | OSS endpoint.                   |
| `region_name`               | string      |                                  `cn-hangzhou` | OSS region.                     |
| `access_key` / `secret_key` | string/null |                                         `null` | Aliyun credentials.             |
| `security_token`            | string/null |                                         `null` | Optional STS token.             |

The current implementation is mock-grade only and has not been validated against the real cloud service; it is not recommended for direct production use.

### 6.4 `s3_vectors` and `qdrant`

Fields for these two providers are validated by mem0; AgentStore only performs normalization and capability checks. The fields explicitly used by the installer template are:

| provider     | Field                  | Description                                                     |
| ------------ | ---------------------- | --------------------------------------------------------------- |
| `s3_vectors` | `vector_bucket_name`   | AWS vector bucket name                                          |
| `s3_vectors` | `collection_name`      | Template example: `mem0`                                        |
| `s3_vectors` | `embedding_model_dims` | Inferred by AgentStore when omitted; maximum 4096 dimensions    |
| `s3_vectors` | `distance_metric`      | Template example: `cosine`                                      |
| `s3_vectors` | `region_name`          | AWS region; template example: `us-east-1`                       |
| `qdrant`     | `path`                 | Local Qdrant data directory, for example `~/.agentstore/qdrant` |
| `qdrant`     | `collection_name`      | Template example: `mem0`                                        |
| `qdrant`     | `embedding_model_dims` | Must match the embedder output                                  |

## 7. `env`

`env` is an arbitrary environment variable mapping. Scalar values are converted to strings before being injected into the process environment; existing shell environment variables take precedence.

| Option                     | Type   | Code default                                                   | Description                                                                                                                                                                                                                                                                                                                                                                       |
| -------------------------- | ------ | -------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `env.HF_HUB_OFFLINE`       | string | Unset                                                          | Offline mode for fastembed/Hugging Face. We recommend writing `"0"` or `"1"` and providing a complete pre-provisioned cache. It is not a global network-disable switch for AgentStore.                                                                                                                                                                                            |
| `env.HF_ENDPOINT`          | string | Unset                                                          | Hugging Face endpoint or mirror, for example `https://hf-mirror.com`.                                                                                                                                                                                                                                                                                                             |
| `env.FASTEMBED_CACHE_PATH` | string | `~/.cache/agentstore-fastembed`                                | Default fastembed model cache, resolved from the user's home directory. An explicit override can point to a pre-provisioned cache but must be an absolute path; the service does not expand `~` in this environment value.                                                                                                                                                        |
| `env.MEM0_TELEMETRY`       | string | `"false"` (injected by AgentStore; mem0 itself defaults to on) | mem0 telemetry switch. AgentStore sets `"false"` before the first mem0 import; writing `"true"` sends anonymous usage events to PostHog containing an unsalted MD5 identity, anonymous UUID, system fingerprint, collection names, and source IP (never memory text or queries) - keep it off for private deployments. `MEM0_TELEMETRY_SAMPLE_RATE=0` does not disable telemetry. |
| `env.MEM0_DIR`             | string | `~/.agentstore/.mem0`                                          | mem0 local state root for `history.db`, `config.json`, and migration lock files. An absolute path relocates it; it must apply before the first mem0 import.                                                                                                                                                                                                                       |

`MEM0_TELEMETRY`/`MEM0_DIR` from `env` are injected by AgentStore's mem0 bootstrap before the first `import mem0` (shell env > this config > defaults); restart the service after changing them. See [User Manual section 2.5](manual.md#25-local-state-and-telemetry) for state file locations and telemetry risks.

Before strict offline use, prepare the complete model cache and run:

```bash
agentstore embedder prefetch --offline
```

## 8. `llm`

The entire `llm` section is passed to mem0. The table below covers fields explicitly used by the AgentStore template and code; other mem0/provider-specific fields can be passed through, but their defaults are determined by the corresponding provider.

| Option                             | Type        | Template recommendation/notes                                                                                                    |
| ---------------------------------- | ----------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `llm.provider`                     | string      | `ollama` in the template; use `openai` for an OpenAI-compatible gateway.                                                         |
| `llm.config.model`                 | string      | Memory extraction model; the Ollama template uses `qwen3:latest`.                                                                |
| `llm.config.ollama_base_url`       | string      | Ollama address; the template uses `http://127.0.0.1:11434`.                                                                      |
| `llm.config.openai_base_url`       | string      | OpenAI-compatible API address.                                                                                                   |
| `llm.config.api_key`               | string/null | LLM API credential; supports `${VAR}`.                                                                                           |
| `llm.config.max_tokens`            | int         | `8192` in the template; reasoning models require output space reserved for the thinking process. Does not control consolidation. |
| `llm.config.is_reasoning_model`    | bool        | Set to `true` for reasoning models so that mem0 uses the reasoning-model parameter path.                                         |
| `llm.config.temperature` / `top_p` | number      | Optional sampling parameters; whether they are sent and their defaults are determined by mem0/provider.                          |

ecloud's `moma/kimi-k3.1-pro` rejects any explicit `temperature` or `top_p`, including the value `1`. In this case, set `is_reasoning_model: true` and do not add sampling parameters separately.

Background consolidation directly reads `llm.config.openai_base_url`, `api_key`, and `model`; its output limit is independently controlled by `consolidation.max_tokens`. It does not automatically reuse the Ollama provider configuration.

## 9. `embedder`

The entire `embedder` section is likewise passed to mem0.

| Option                            | Type        | Template recommendation/notes                                                                                                  |
| --------------------------------- | ----------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `embedder.provider`               | string      | `ollama`, `fastembed`, or `openai`; the template defaults to `ollama`.                                                         |
| `embedder.config.model`           | string      | The Ollama template uses `qwen3-embedding:4b`; `intfloat/multilingual-e5-large` is recommended for multilingual fastembed use. |
| `embedder.config.ollama_base_url` | string      | Ollama address; the template uses `http://127.0.0.1:11434`.                                                                    |
| `embedder.config.openai_base_url` | string      | OpenAI-compatible embedding API address.                                                                                       |
| `embedder.config.api_key`         | string/null | Embedding API credential.                                                                                                      |

AgentStore automatically infers dimensions from the model name:

| Model name contains                                            |         Dimensions |
| -------------------------------------------------------------- | -----------------: |
| `nomic-embed-text`                                             |                768 |
| `qwen3-embedding:0.6b` / `4b` / `8b`                           | 1024 / 2560 / 4096 |
| `text-embedding-3-small` / `3-large` / `ada-002`               | 1536 / 3072 / 1536 |
| `gte-large` / `gte-base`                                       |         1024 / 768 |
| `multilingual-e5-large`                                        |               1024 |
| `bge-small-en-v1.5` / `bge-base-en-v1.5` / `bge-large-en-v1.5` |   384 / 768 / 1024 |
| `bge-m3`                                                       |               1024 |
| Unmatched model                                                |    2560 (fallback) |

Explicit `vector_store.<provider>.embedding_model_dims` takes precedence over automatic inference. After changing the model or dimensions, you must perform the corresponding vector migration/re-embedding procedure and cannot continue using an incompatible old table.

## 10. `budget`

| Option                                          | Type | Code default | Description                                                                                        |
| ----------------------------------------------- | ---- | -----------: | -------------------------------------------------------------------------------------------------- |
| `budget.daily_token_limit`                      | int  |          `0` | Limit on prompt + completion tokens for all AgentStore LLM calls per UTC day; `0` means unlimited. |
| `budget.llm_calls_per_minute_limit`             | int  |         `60` | Sliding 60-second LLM call limit across all AgentStore paths; `0` means unlimited.                 |
| `budget.llm_calls_per_session_per_minute_limit` | int  |         `10` | Sliding 60-second LLM call limit per memory session; `0` means unlimited.                          |
| `budget.daily_s3_ops_limit`                     | int  |      `30000` | Soft daily limit on S3 operations across all devices (UTC); `0` means unlimited.                   |
| `budget.daily_s3_bytes_limit`                   | int  | `3221225472` | Soft daily limit on S3 payload bytes across all devices; defaults to 3 GiB. `0` means unlimited.   |

S3 limits provide cost protection rather than a real-time hard circuit breaker: once the limits are reached, automatic session backups and consolidation pause, while interactive memory operations and manual commands remain available. Use `agentstore usage` to view usage.

## 11. `redaction`

| Option              | Type | Code default | Description                                                                                                                                       |
| ------------------- | ---- | -----------: | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `redaction.enabled` | bool |      `false` | Replaces sensitive values with typed placeholders before memory writes and all LLM egress. Raw sessions and knowledge evidence remain unredacted. |

Built-in rules cover private keys, URL credentials, cookies, bearer/JWT tokens, API keys, email addresses, long numbers, and high-entropy IDs; there is currently no YAML configuration for custom regular expressions. The legacy key `consolidation.redaction.enabled` is used as a compatibility alias only when top-level `redaction.enabled` is not set.

## 12. `memory`

| Option                                     | Type  | Code default | Description                                                                                                                                           |
| ------------------------------------------ | ----- | -----------: | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory.list_top_k`                        | int   |      `10000` | Limit for full memory reads, preventing silent truncation by mem0's smaller default limit; CLI pagination is also available.                          |
| `memory.exact_hash_dedup_interval_seconds` | float |        `600` | Throttling interval for exact-hash full-table deduplication maintenance per user. `<=0` means running it on every write, not disabling deduplication. |
| `memory.include_profiles`                  | bool  |      `false` | Whether to append the profile channel during searches; independent of whether profiles are generated.                                                 |
| `memory.profiles_top_m`                    | int   |          `2` | Maximum number of profile pages appended per search.                                                                                                  |
| `memory.profiles_max_chars`                | int   |       `1500` | Total character budget for appended profiles.                                                                                                         |

## 13. `consolidation`

### 13.1 Top-Level Fields

| Option                                   | Type | Code default | Description                                                                                      |
| ---------------------------------------- | ---- | -----------: | ------------------------------------------------------------------------------------------------ |
| `consolidation.enabled`                  | bool |       `true` | Whether the background consolidation service is allowed to start.                                |
| `consolidation.auto`                     | bool |       `true` | Whether idle triggering occurs automatically; when `false`, only manual triggering is available. |
| `consolidation.idle_seconds`             | int  |        `600` | How long a session must remain quiet before becoming a consolidation candidate.                  |
| `consolidation.batch_size`               | int  |          `2` | Maximum number of sessions processed per round.                                                  |
| `consolidation.interval_seconds`         | int  |         `60` | Base background polling interval.                                                                |
| `consolidation.idle_backoff_max_seconds` | int  |        `600` | Upper bound for exponential backoff during consecutive rounds with no work.                      |
| `consolidation.delay_seconds`            | int  |         `10` | Processing delay between sessions.                                                               |
| `consolidation.max_retries`              | int  |          `3` | Maximum retries for a single session.                                                            |
| `consolidation.max_tokens`               | int  |      `16384` | Per-call output limit for the consolidation LLM; independent of `llm.config.max_tokens`.         |

### 13.2 `episodes`

| Option                           | Type | Code default | Description                                    |
| -------------------------------- | ---- | -----------: | ---------------------------------------------- |
| `consolidation.episodes.enabled` | bool |       `true` | Whether to perform episode session extraction. |

### 13.3 `rules`

| Option                                         | Type   | Code default | Description                                                                                                                                             |
| ---------------------------------------------- | ------ | -----------: | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `consolidation.rules.enabled`                  | bool   |       `true` | Whether to perform rule generalization and related processing.                                                                                          |
| `consolidation.rules.min_cluster`              | int    |          `3` | Minimum number of members in a rule cluster.                                                                                                            |
| `consolidation.rules.similarity`               | float  |       `0.75` | Similarity threshold for clustering episode neighbors.                                                                                                  |
| `consolidation.rules.anchor_df_ratio`          | float  |       `0.05` | Document frequency ratio limit for rare anchors, preventing common anchors from joining clusters into an excessively large cluster.                     |
| `consolidation.rules.top_k`                    | int    |          `7` | Number of neighbors retrieved for each episode.                                                                                                         |
| `consolidation.rules.max_per_window`           | int    |          `2` | Maximum number of clusters generalized per window.                                                                                                      |
| `consolidation.rules.scene_gate`               | bool   |      `false` | Whether to enable scene gating; `false` allows cross-project processing, and the code recommends this default only when using `neighbor_mode: keyword`. |
| `consolidation.rules.max_rules_per_cluster`    | int    |          `5` | Maximum number of rules per cluster.                                                                                                                    |
| `consolidation.rules.neighbor_mode`            | string |    `keyword` | `keyword` uses BM25 bag-of-words bucketing; `vector` uses hybrid vector retrieval.                                                                      |
| `consolidation.rules.bm25_k`                   | float  |        `1.5` | Steepness of BM25 sigmoid normalization in `keyword` mode.                                                                                              |
| `consolidation.rules.recount_interval_seconds` | int    |      `86400` | Fallback interval for a full recount of episode counters.                                                                                               |

### 13.4 `tasks`

| Option                               | Type | Code default | Description                                                |
| ------------------------------------ | ---- | -----------: | ---------------------------------------------------------- |
| `consolidation.tasks.enabled`        | bool |       `true` | Whether to generate interrupted-task recovery cards.       |
| `consolidation.tasks.idle_seconds`   | int  |       `1800` | Idle threshold before a session is considered interrupted. |
| `consolidation.tasks.max_per_window` | int  |          `2` | Maximum number of tasks processed per window.              |

### 13.5 `profiles`

| Option                                          | Type | Code default | Description                                                                                |
| ----------------------------------------------- | ---- | -----------: | ------------------------------------------------------------------------------------------ |
| `consolidation.profiles.enabled`                | bool |      `false` | Whether to generate entity persona/profile pages; disabled by default.                     |
| `consolidation.profiles.min_mentions`           | int  |          `3` | Minimum number of factual memory mentions required for an entity.                          |
| `consolidation.profiles.min_evidence`           | int  |          `2` | Number of distinct supporting evidence items required to promote a candidate to a profile. |
| `consolidation.profiles.max_memories`           | int  |         `50` | Maximum number of evidence memories used per entity.                                       |
| `consolidation.profiles.max_entities_per_round` | int  |         `10` | Maximum number of entities processed per round to limit LLM costs.                         |

The generation switch is `consolidation.profiles.enabled`, while the retrieval injection switch is `memory.include_profiles`; neither can replace the other.

## 14. `plugins`

`plugins.agentstore` is the unified runtime configuration for the OpenCode/zl plugins. The plugins read it directly; the API service does not consume it. Write it to `~/.agentstore/config.yaml`. If the YAML file is missing or invalid, it is treated as empty; `~/.agentstore/.mem0/settings.json` still provides per-key fallback, then the legacy `~/.mem0/settings.json`.

```yaml
plugins:
  agentstore:
    capture_every: 10
    global_search: true
    default_scope: project
    artifact_capture: true
    artifact_ignore_paths:
      - /tmp/opencode
    opencode: # OpenCode-only overrides
      artifact_capture: false
    zl: # zl-only overrides
      capture_every: 5
```

| Key                                                   | Type    | Default                                                                | Description                                                                                                                                     |
| ----------------------------------------------------- | ------- | ---------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `plugins.agentstore.capture_every`                    | int     | `10`                                                                   | Number of buffered user messages per automatic extraction batch.                                                                                |
| `plugins.agentstore.global_search`                    | bool    | `true`                                                                 | Whether automatic recall spans all projects for the current user; `false` limits it to the current project.                                     |
| `plugins.agentstore.default_scope`                    | string  | `project`                                                              | Scope used when a tool omits `scope`: `project`, `session`, or `global`.                                                                        |
| `plugins.agentstore.compaction_min_interval_seconds`  | int     | `1800`                                                                 | Minimum interval between automatic compaction summary writes/recalls in one session; `0` disables the throttle.                                 |
| `plugins.agentstore.auto_recall_min_interval_seconds` | int     | `60`                                                                   | Minimum interval between automatic prompt/resume/error recall searches in one session; `0` disables the throttle.                               |
| `plugins.agentstore.artifact_capture`                 | bool    | `true`                                                                 | Whether to auto-archive out-of-project documents/images; the explicit `save_artifact` tool is unaffected.                                       |
| `plugins.agentstore.artifact_ignore_paths`            | list    | `[]`                                                                   | Paths skipped by auto-capture; supports `~`, resolves relative paths against the launch/session directory, and matches by path-boundary prefix. |
| `plugins.agentstore.artifact_extensions`              | list    | `[md, markdown, pdf, pptx, docx, html, htm, png, jpg, jpeg, txt, svg]` | Overrides the auto-capture extension allowlist; leading dots are stripped, values lowercased and deduplicated.                                  |
| `plugins.agentstore.opencode` / `.zl`                 | mapping | empty                                                                  | Per-host overrides for scalar keys above; nested objects are not treated as setting values.                                                     |

Merge precedence, lowest to highest: legacy `~/.mem0/settings.json` per-key fallback < `~/.agentstore/.mem0/settings.json` < shared `plugins.agentstore` < host override `plugins.agentstore.opencode`/`.zl`. Plugin options (`artifactCapture`, `artifactIgnorePaths`, `artifactExtensions`) apply only to artifact settings: `artifactCapture: false` or `artifact_capture: false` disables capture; `artifactExtensions` overrides `artifact_extensions`; `artifactIgnorePaths` is unioned with `artifact_ignore_paths`. `capture_every`, `default_scope`, and throttle values are read fresh on each operation; `global_search`, `artifact_capture`, extensions, and ignore paths are read at plugin startup, so restart OpenCode/zl after changing them.

`AGENTSTORE_CONFIG` overrides the `config.yaml` path; `AGENTSTORE_SETTINGS` overrides the plugin JSON settings path (when set, legacy `~/.mem0/settings.json` is not read) and is also used for test injection.

## 15. Compatibility Keys and Internally Generated Fields

- `sync.opencode_url`: legacy single OpenCode target; new configurations use `sync.targets`.
- `consolidation.redaction.enabled`: legacy redaction switch; new configurations use top-level `redaction.enabled`.
- `history_db_path` and mem0 `version`: not written to YAML. `version` is generated internally when AgentStore builds the mem0 configuration; `history_db_path` is left to mem0's default under `MEM0_DIR` (default `~/.agentstore/.mem0/history.db`).
- LanceDB's `local_mirror_enabled`, `local_mirror_path`, and `local_mirror_max_bytes` are currently constructor parameters only. They are not in the registered YAML schema and cannot be used as supported configuration keys.

After modifying the configuration, restart the service first, then run `agentstore doctor` to check endpoint, credential, embedder, and bucket connectivity.
