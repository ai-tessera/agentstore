# AgentStore 配置参考

本文介绍 `~/.agentstore/config.yaml` 中 AgentStore 当前支持的全部自有配置项，以及安装模板显式使用的 mem0 LLM、embedder 和向量后端字段。

- [中文手册：完整配置示例](manual.md#附录-a完整配置示例)
- [English manual: complete configuration example](../../en/user/manual.md#appendix-a-complete-configuration-example)
- 安装器模板：`agentstore_cli/templates/config.yaml`

> “代码默认”指省略该键时 AgentStore 实际采用的值；“模板推荐”指安装器写入新配置的值，两者不一定相同。`llm`、`embedder` 和规范化后的 `vector_store.<provider>` 会传给 mem0，其他 provider 专有字段由 mem0 校验，不属于 AgentStore 自有配置 Schema。

## 1. 配置加载与通用规则

### 1.1 配置文件位置

API 服务按以下顺序查找配置：

1. `AGENTSTORE_CONFIG` 指定的有效路径；
2. `~/.agentstore/config.yaml`；
3. 当前工作目录下的 `./config.yaml`；
4. 开发仓库中的 `tests/test_config.yaml`（仅作为开发/测试兜底）。

正常使用建议固定为 `~/.agentstore/config.yaml`。修改后需要重启服务，例如：

```bash
systemctl --user restart agentstore
```

### 1.2 环境变量替换

任意字符串、列表或字典值都支持 `${VAR_NAME}`：

```yaml
storage:
  s3:
    access_key: ${S3_ACCESS_KEY}
    secret_key: ${S3_SECRET_KEY}
llm:
  config:
    api_key: ${LLM_API_KEY}
```

未定义的环境变量不会被替换为空字符串，而会保留 `${VAR_NAME}` 原文。顶层 `env` 节会先通过 `os.environ.setdefault()` 注入进程环境，因此已经存在的 shell 环境变量优先。后台服务的 credential exports 还有独立合并逻辑；建议固定一种凭证来源，避免 shell、`~/.agentstore/exports` 和 YAML 同时设置不同值。

### 1.3 顶层配置节总览

| 配置节          | 是否必须   | 用途                                        |
| --------------- | ---------- | ------------------------------------------- |
| `identity`      | 否         | 跨设备共享的记忆用户命名空间                |
| `sync`          | 否         | OpenCode、zl、Codex 会话备份                |
| `storage`       | 生产环境是 | 原始会话、知识证据、artifact 和状态对象存储 |
| `artifacts`     | 否         | 单个 artifact 大小上限                      |
| `plugins`       | 否         | OpenCode/zl 插件运行时设置（仅插件读取）    |
| `vector_store`  | 是         | 向量索引后端                                |
| `env`           | 否         | 注入进程环境变量                            |
| `llm`           | 是         | mem0 记忆提炼模型                           |
| `budget`        | 否         | LLM 与 S3 用量保护                          |
| `redaction`     | 否         | 记忆写入和 LLM 出口脱敏                     |
| `embedder`      | 是         | 向量生成模型                                |
| `memory`        | 否         | 记忆读取、去重和 profile 检索               |
| `consolidation` | 否         | 后台 episode、rule、task、profile 整合      |

## 2. `identity`

| 配置项             | 类型   | 代码默认  | 说明                                                                 |
| ------------------ | ------ | --------- | -------------------------------------------------------------------- |
| `identity.user_id` | string | `default` | 所有记忆读写都会归一到此用户命名空间。跨设备共享记忆时必须保持一致。 |

## 3. `sync`

### 3.1 顶层字段

| 配置项                              | 类型   |                代码默认 | 说明                                                                                                                                     |
| ----------------------------------- | ------ | ----------------------: | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `sync.enabled`                      | bool   |                 `false` | 会话自动备份总开关；还需要有效的 target 和目录配置。                                                                                     |
| `sync.directory`                    | string |   `""`；模板推荐 `auto` | API target 的默认项目目录。`auto` 通过 Agent 的 `/project` 接口发现项目；也可指定单个项目目录。                                          |
| `sync.interval_seconds`             | int    |                    `30` | 后台轮询间隔，单位秒。                                                                                                                   |
| `sync.export_quiet_seconds`         | int    |                   `120` | 检测到后续会话更新时，若会话已静默至少这么多秒，则写完整 checkpoint。设为 `0` 可恢复每次检测到变化都完整导出的旧行为；未变化会话会跳过。 |
| `sync.export_max_staleness_seconds` | int    |                  `1800` | 检测到后续会话更新时，若上一份完整快照已至少陈旧这么多秒，则写完整 checkpoint；它不是针对未变化会话的独立计时器。                        |
| `sync.targets`                      | list   |                  未设置 | 多 target 配置；非空时优先于 legacy `sync.opencode_url`。                                                                                |
| `sync.opencode_url`                 | string | `http://127.0.0.1:4096` | legacy 单 OpenCode target 地址；新配置推荐使用 `sync.targets`。                                                                          |

### 3.2 Agent API target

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

| 字段        | 类型              | 默认值                | 说明                                             |
| ----------- | ----------------- | --------------------- | ------------------------------------------------ |
| target 整体 | string 或 mapping | 无                    | 字符串形式被视为 URL，并使用 `agent: opencode`。 |
| `url`       | string            | 必填                  | Agent serve API 地址，末尾 `/` 会被移除。        |
| `agent`     | string            | `opencode`            | 已知专用类型为 `opencode`、`zl`。                |
| `directory` | string            | 继承 `sync.directory` | 覆盖此 target 的项目目录或 `auto`。              |

### 3.3 文件系统 target

用于备份 Codex rollout JSONL：

```yaml
sync:
  enabled: true
  targets:
    - type: filesystem
      path: ~/.codex/sessions
      agent: codex
```

| 字段        | 类型   | 默认值                        | 说明                                                                                                           |
| ----------- | ------ | ----------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `type`      | string | 必填                          | 文件系统 target 必须设为 `filesystem`。                                                                        |
| `path`      | string | 必填                          | 递归扫描 `rollout-*.jsonl` 的根目录，支持 `~`。                                                                |
| `agent`     | string | `codex`                       | 写入同步游标的 `source_agent`。                                                                                |
| `directory` | string | 规范化时继承 `sync.directory` | 文件系统 target 接受该字段，但扫描器目前会忽略它；游标中的目录和项目元数据来自 rollout 的 `session_meta.cwd`。 |

文件以 `(mtime, size)` 检变；变化后重新上传完整文件，而不是只上传尾部。

## 4. `storage`

| 配置项                    | 类型        | 代码默认                   | 说明                                          |
| ------------------------- | ----------- | -------------------------- | --------------------------------------------- |
| `storage.backend`         | string      | `local`                    | `s3` 或 `local`；生产环境推荐 `s3`。          |
| `storage.path`            | string      | `./data`                   | `local` 后端的本地对象存储根目录，支持 `~`。  |
| `storage.s3.endpoint_url` | string/null | `null`                     | S3 兼容服务 endpoint；AWS 可按需省略。        |
| `storage.s3.bucket`       | string      | 内部兜底 `agentstore-demo` | 普通对象 bucket，生产环境必须显式修改。       |
| `storage.s3.prefix`       | string      | `""`                       | 可选对象 key 前缀，用于同 bucket 多环境隔离。 |
| `storage.s3.region`       | string/null | `null`                     | 传给 boto3 的 region；EOS 示例为 `jinan1`。   |
| `storage.s3.access_key`   | string/null | `null`                     | 静态 AccessKey；省略时由 boto3 凭证链处理。   |
| `storage.s3.secret_key`   | string/null | `null`                     | 静态 SecretKey。                              |

`storage.s3.prefix` 不会自动修改向量后端的 `s3_uri`。使用同一 bucket 隔离环境时，两处必须分别设置。

本地试用模式：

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

本地模式存在节点或磁盘故障导致数据丢失的风险，不应替代生产 bucket。

## 5. `artifacts`

| 配置项                  | 类型 | 代码默认 | 说明                                                                                                          |
| ----------------------- | ---- | -------: | ------------------------------------------------------------------------------------------------------------- |
| `artifacts.max_size_mb` | int  |   `5120` | 单个 artifact 的硬上限，按 MiB 转换为字节。默认 5 GiB 对应 S3 单次 PUT 上限；超限写入会触发校验错误并被拒绝。 |

## 6. `vector_store`

配置形式为：

```yaml
vector_store:
  provider: lancedb_s3
  lancedb_s3:
    s3_uri: s3://your-bucket/vectors/
```

支持的 provider：

| provider             | 用途                                                  | 距离度量                             |
| -------------------- | ----------------------------------------------------- | ------------------------------------ |
| `lancedb_s3`         | 默认；LanceDB 表存放在 S3 兼容对象存储                | `cosine`、`euclidean`、`dot_product` |
| `qdrant`             | 本地试用/开发                                         | `cosine`、`euclidean`、`dot`         |
| `s3_vectors`         | AWS S3 Vectors，mem0 内置 provider                    | `cosine`、`euclidean`                |
| `mobilecloud`        | 移动云 EOS 向量桶                                     | `cosine`、`euclidean`、`dot_product` |
| `aliyun_oss_vectors` | 阿里云 OSS Vectors；当前为 mock-grade，未经真实云验证 | `cosine`、`euclidean`                |

当 `storage.s3` 非空时，向量配置中未显式设置的 `endpoint_url`、`region_name`、`access_key`、`secret_key` 会从 `storage.s3` 继承；向量配置中的显式值优先。普通 bucket 与向量 bucket 位于不同云时，应在向量配置中完整填写 endpoint、region 和凭证。

`embedding_model_dims` 缺省时由 AgentStore 根据 embedder 模型自动推断，显式值优先。更换 embedder 或维度后不能直接混用旧向量表，应按迁移流程重新嵌入。

### 6.1 `lancedb_s3`

| 配置项                       | 类型        |                       默认值 | 说明                                                         |
| ---------------------------- | ----------- | ---------------------------: | ------------------------------------------------------------ |
| `s3_uri`                     | string      |                         必填 | LanceDB 表的 `s3://...` 地址。                               |
| `collection_name`            | string      |                       `mem0` | 集合/表名。                                                  |
| `embedding_model_dims`       | int         | 自动推断；Schema 兜底 `2560` | 向量维度，必须与 embedder 输出一致。                         |
| `distance_metric`            | string      |                     `cosine` | 距离度量。                                                   |
| `endpoint_url`               | string/null |                继承或 `null` | S3 兼容 endpoint。                                           |
| `region_name`                | string/null |                继承或 `null` | S3 region。                                                  |
| `access_key` / `secret_key`  | string/null |                继承或 `null` | 向量 bucket 凭证。                                           |
| `embedder_model`             | string/null |                     自动写入 | 用于 `_meta.json` 的模型身份记录，通常不需要手工配置。       |
| `hybrid`                     | bool        |                       `true` | 启用向量 + BM25 混合检索；FTS 不可用时自动降级为纯语义检索。 |
| `optimize_every_commits`     | int         |                         `50` | 每 N 次 commit 执行 optimize；`0` 禁用周期优化。             |
| `optimize_on_open_fragments` | int         |                         `20` | 打开表时 fragment 数超过此阈值才优化；`0` 禁用。             |

### 6.2 `mobilecloud`

| 配置项                      | 类型        |                                 默认值 | 说明                                      |
| --------------------------- | ----------- | -------------------------------------: | ----------------------------------------- |
| `vector_bucket_name`        | string      |                                   必填 | 移动云向量 bucket 名称。                  |
| `collection_name`           | string      |                                 `mem0` | 向量索引名。                              |
| `embedding_model_dims`      | int         |           自动推断；Schema 兜底 `2560` | 最大支持 4096 维。                        |
| `distance_metric`           | string      |                               `cosine` | 距离度量。                                |
| `endpoint_url`              | string      | `http://eos-vectors.jinan.cmecloud.cn` | 向量服务 endpoint；双云部署必须显式核对。 |
| `region_name`               | string      |                               `jinan1` | 服务 region。                             |
| `access_key` / `secret_key` | string/null |                          继承或 `null` | 移动云凭证。                              |

该后端的 topK 上限为 30。metadata 接受字符串和字符串数组：数字与布尔值会转换为字符串，`None` 值会被丢弃，字典会 JSON 编码。超出后端其余能力的值会降级处理。

### 6.3 `aliyun_oss_vectors`

| 配置项                      | 类型        |                         默认值 | 说明                     |
| --------------------------- | ----------- | -----------------------------: | ------------------------ |
| `vector_bucket_name`        | string      |                           必填 | 阿里云向量 bucket 名称。 |
| `collection_name`           | string      |                         `mem0` | 向量索引名。             |
| `embedding_model_dims`      | int         |   自动推断；Schema 兜底 `2560` | 最大支持 4096 维。       |
| `distance_metric`           | string      |                       `cosine` | 不支持 `dot_product`。   |
| `endpoint_url`              | string      | `oss-cn-hangzhou.aliyuncs.com` | OSS endpoint。           |
| `region_name`               | string      |                  `cn-hangzhou` | OSS region。             |
| `access_key` / `secret_key` | string/null |                         `null` | 阿里云凭证。             |
| `security_token`            | string/null |                         `null` | 可选 STS token。         |

当前实现仅为 mock-grade，未经真实云服务验证，不建议直接用于生产。

### 6.4 `s3_vectors` 与 `qdrant`

这两个 provider 的字段由 mem0 校验，AgentStore 只做规范化和能力检查。安装模板显式使用的字段如下：

| provider     | 字段                   | 说明                                              |
| ------------ | ---------------------- | ------------------------------------------------- |
| `s3_vectors` | `vector_bucket_name`   | AWS 向量 bucket 名称                              |
| `s3_vectors` | `collection_name`      | 模板示例为 `mem0`                                 |
| `s3_vectors` | `embedding_model_dims` | 缺省由 AgentStore 推断；最大 4096 维              |
| `s3_vectors` | `distance_metric`      | 模板示例为 `cosine`                               |
| `s3_vectors` | `region_name`          | AWS region，模板示例为 `us-east-1`                |
| `qdrant`     | `path`                 | 本地 Qdrant 数据目录，例如 `~/.agentstore/qdrant` |
| `qdrant`     | `collection_name`      | 模板示例为 `mem0`                                 |
| `qdrant`     | `embedding_model_dims` | 必须与 embedder 输出一致                          |

## 7. `env`

`env` 是任意环境变量映射，标量值会转成字符串后注入进程环境；已有 shell 环境优先。

| 配置项                     | 类型   | 代码默认                                            | 说明                                                                                                                                                                                                                                                                   |
| -------------------------- | ------ | --------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `env.HF_HUB_OFFLINE`       | string | 未设置                                              | fastembed/Hugging Face 离线模式。建议写 `"0"` 或 `"1"`，并配合完整预置缓存。它不是 AgentStore 的全局禁网开关。                                                                                                                                                         |
| `env.HF_ENDPOINT`          | string | 未设置                                              | Hugging Face endpoint 或镜像，例如 `https://hf-mirror.com`。                                                                                                                                                                                                           |
| `env.FASTEMBED_CACHE_PATH` | string | `~/.cache/agentstore-fastembed`                     | 默认 fastembed 模型缓存目录，由用户 home 目录解析。显式覆盖时可指向预置缓存，但必须使用绝对路径；服务不会展开该环境值中的 `~`。                                                                                                                                        |
| `env.MEM0_TELEMETRY`       | string | `"false"`（AgentStore 默认注入；mem0 自身默认开启） | mem0 遥测开关。AgentStore 在首次导入 mem0 前默认设为 `"false"`；写 `"true"` 会向 PostHog 发送匿名使用事件，包含未加盐 MD5 身份、匿名 UUID、系统指纹、collection 名与来源 IP（不含记忆正文与查询），私有化部署建议保持关闭。`MEM0_TELEMETRY_SAMPLE_RATE=0` 不等于关闭。 |
| `env.MEM0_DIR`             | string | `~/.agentstore/.mem0`                               | mem0 本地状态根目录，保存 `history.db`、`config.json` 与迁移锁文件。可改为绝对路径迁移到其他位置；必须在首次导入 mem0 前生效。                                                                                                                                         |

`env` 中的 `MEM0_TELEMETRY`/`MEM0_DIR` 由 AgentStore 的 mem0 启动引导在首次 `import mem0` 前注入（shell 环境 > 本配置 > 默认值）；修改后需重启服务。本地状态文件位置与遥测风险详见[用户手册 2.5 节](manual.md#25-本地状态与遥测)。

严格离线使用前，先准备完整模型缓存，并执行：

```bash
agentstore embedder prefetch --offline
```

## 8. `llm`

`llm` 整体传给 mem0。下表覆盖 AgentStore 模板和代码显式使用的字段；其他 mem0/provider 专有字段可以透传，但默认值由对应 provider 决定。

| 配置项                             | 类型        | 模板推荐/说明                                                             |
| ---------------------------------- | ----------- | ------------------------------------------------------------------------- |
| `llm.provider`                     | string      | 模板为 `ollama`；OpenAI 兼容网关使用 `openai`。                           |
| `llm.config.model`                 | string      | 记忆提炼模型；Ollama 模板为 `qwen3:latest`。                              |
| `llm.config.ollama_base_url`       | string      | Ollama 地址，模板为 `http://127.0.0.1:11434`。                            |
| `llm.config.openai_base_url`       | string      | OpenAI 兼容 API 地址。                                                    |
| `llm.config.api_key`               | string/null | LLM API 凭证，支持 `${VAR}`。                                             |
| `llm.config.max_tokens`            | int         | 模板为 `8192`；推理模型需要为思考过程预留输出空间。不控制 consolidation。 |
| `llm.config.is_reasoning_model`    | bool        | 对推理模型设为 `true`，让 mem0 走推理模型参数路径。                       |
| `llm.config.temperature` / `top_p` | number      | 可选采样参数；是否发送及默认值由 mem0/provider 决定。                     |

ecloud 的 `moma/kimi-k3.1-pro` 拒绝任何显式 `temperature` 或 `top_p`，包括值 `1`。此时应设置 `is_reasoning_model: true`，不要另行加入采样参数。

后台 consolidation 直接读取 `llm.config.openai_base_url`、`api_key` 和 `model`，其输出上限由 `consolidation.max_tokens` 独立控制；它不会自动复用 Ollama provider 配置。

## 9. `embedder`

`embedder` 同样整体传给 mem0。

| 配置项                            | 类型        | 模板推荐/说明                                                                                |
| --------------------------------- | ----------- | -------------------------------------------------------------------------------------------- |
| `embedder.provider`               | string      | `ollama`、`fastembed` 或 `openai`；模板默认为 `ollama`。                                     |
| `embedder.config.model`           | string      | Ollama 模板为 `qwen3-embedding:4b`；多语言 fastembed 推荐 `intfloat/multilingual-e5-large`。 |
| `embedder.config.ollama_base_url` | string      | Ollama 地址，模板为 `http://127.0.0.1:11434`。                                               |
| `embedder.config.openai_base_url` | string      | OpenAI 兼容 embedding API 地址。                                                             |
| `embedder.config.api_key`         | string/null | embedding API 凭证。                                                                         |

AgentStore 按模型名自动推断维度：

| 模型名包含                                                     |               维度 |
| -------------------------------------------------------------- | -----------------: |
| `nomic-embed-text`                                             |                768 |
| `qwen3-embedding:0.6b` / `4b` / `8b`                           | 1024 / 2560 / 4096 |
| `text-embedding-3-small` / `3-large` / `ada-002`               | 1536 / 3072 / 1536 |
| `gte-large` / `gte-base`                                       |         1024 / 768 |
| `multilingual-e5-large`                                        |               1024 |
| `bge-small-en-v1.5` / `bge-base-en-v1.5` / `bge-large-en-v1.5` |   384 / 768 / 1024 |
| `bge-m3`                                                       |               1024 |
| 未匹配模型                                                     |       2560（兜底） |

显式 `vector_store.<provider>.embedding_model_dims` 优先于自动推断。更换模型或维度后必须执行相应的向量迁移/重嵌入流程，不能继续使用不兼容的旧表。

## 10. `budget`

| 配置项                                          | 类型 |     代码默认 | 说明                                                                          |
| ----------------------------------------------- | ---- | -----------: | ----------------------------------------------------------------------------- |
| `budget.daily_token_limit`                      | int  |          `0` | UTC 日内所有 AgentStore LLM 调用的 prompt + completion token 上限；`0` 不限。 |
| `budget.llm_calls_per_minute_limit`             | int  |         `60` | 所有 AgentStore 路径的滑动 60 秒 LLM 调用上限；`0` 不限。                     |
| `budget.llm_calls_per_session_per_minute_limit` | int  |         `10` | 每个 memory session 的滑动 60 秒 LLM 调用上限；`0` 不限。                     |
| `budget.daily_s3_ops_limit`                     | int  |      `30000` | 所有设备每日 S3 操作数软上限（UTC）；`0` 不限。                               |
| `budget.daily_s3_bytes_limit`                   | int  | `3221225472` | 所有设备每日 S3 载荷字节软上限，默认 3 GiB；`0` 不限。                        |

S3 限额是费用保护而非实时硬熔断：达到上限后自动会话备份和 consolidation 暂停，交互式记忆操作和手动命令仍可使用。使用 `agentstore usage` 查看用量。

## 11. `redaction`

| 配置项              | 类型 | 代码默认 | 说明                                                                                |
| ------------------- | ---- | -------: | ----------------------------------------------------------------------------------- |
| `redaction.enabled` | bool |  `false` | 在记忆写入及所有 LLM 出口前，以类型化占位符替换敏感值。原始会话和知识证据保持原文。 |

内置规则覆盖私钥、URL 凭证、cookie、bearer/JWT、API key、邮箱、长数字和高熵 ID；当前没有 YAML 自定义正则配置。旧键 `consolidation.redaction.enabled` 仅在未设置顶层 `redaction.enabled` 时作为兼容别名使用。

## 12. `memory`

| 配置项                                     | 类型  | 代码默认 | 说明                                                                               |
| ------------------------------------------ | ----- | -------: | ---------------------------------------------------------------------------------- |
| `memory.list_top_k`                        | int   |  `10000` | 全量记忆读取上限，避免 mem0 较小的默认 limit 静默截断；也可用 CLI 分页。           |
| `memory.exact_hash_dedup_interval_seconds` | float |    `600` | 每个用户的精确 hash 全表去重维护节流间隔。`<=0` 表示每次写入都执行，不是关闭去重。 |
| `memory.include_profiles`                  | bool  |  `false` | 搜索时是否附加 profile 通道，与是否生成 profile 相互独立。                         |
| `memory.profiles_top_m`                    | int   |      `2` | 单次搜索最多附加的 profile 页面数。                                                |
| `memory.profiles_max_chars`                | int   |   `1500` | 附加 profile 的总字符预算。                                                        |

## 13. `consolidation`

### 13.1 顶层字段

| 配置项                                   | 类型 | 代码默认 | 说明                                                              |
| ---------------------------------------- | ---- | -------: | ----------------------------------------------------------------- |
| `consolidation.enabled`                  | bool |   `true` | 是否允许启动后台整合服务。                                        |
| `consolidation.auto`                     | bool |   `true` | 是否自动进行空闲触发；`false` 时只能手动触发。                    |
| `consolidation.idle_seconds`             | int  |    `600` | 会话静默多久后进入整合候选。                                      |
| `consolidation.batch_size`               | int  |      `2` | 每轮最多处理的会话数。                                            |
| `consolidation.interval_seconds`         | int  |     `60` | 后台基础轮询间隔。                                                |
| `consolidation.idle_backoff_max_seconds` | int  |    `600` | 连续无工作时指数退避上限。                                        |
| `consolidation.delay_seconds`            | int  |     `10` | 会话之间的处理延迟。                                              |
| `consolidation.max_retries`              | int  |      `3` | 单会话最大重试次数。                                              |
| `consolidation.max_tokens`               | int  |  `16384` | consolidation LLM 单次输出上限，与 `llm.config.max_tokens` 独立。 |

### 13.2 `episodes`

| 配置项                           | 类型 | 代码默认 | 说明                        |
| -------------------------------- | ---- | -------: | --------------------------- |
| `consolidation.episodes.enabled` | bool |   `true` | 是否执行 episode 会话提炼。 |

### 13.3 `rules`

| 配置项                                         | 类型   |  代码默认 | 说明                                                                                             |
| ---------------------------------------------- | ------ | --------: | ------------------------------------------------------------------------------------------------ |
| `consolidation.rules.enabled`                  | bool   |    `true` | 是否执行规则泛化及相关处理。                                                                     |
| `consolidation.rules.min_cluster`              | int    |       `3` | 规则聚类的最小成员数。                                                                           |
| `consolidation.rules.similarity`               | float  |    `0.75` | episode 邻居聚类的相似度阈值。                                                                   |
| `consolidation.rules.anchor_df_ratio`          | float  |    `0.05` | 稀有 anchor 的文档频率比例限制，防止常见 anchor 粘连超大 cluster。                               |
| `consolidation.rules.top_k`                    | int    |       `7` | 每个 episode 检索的邻居数。                                                                      |
| `consolidation.rules.max_per_window`           | int    |       `2` | 每个窗口最多泛化的 cluster 数。                                                                  |
| `consolidation.rules.scene_gate`               | bool   |   `false` | 是否启用场景门控；`false` 表示允许跨项目，代码仅建议在 `neighbor_mode: keyword` 时使用此默认值。 |
| `consolidation.rules.max_rules_per_cluster`    | int    |       `5` | 单个 cluster 的最大规则数。                                                                      |
| `consolidation.rules.neighbor_mode`            | string | `keyword` | `keyword` 使用 BM25 词袋分桶；`vector` 使用混合向量检索。                                        |
| `consolidation.rules.bm25_k`                   | float  |     `1.5` | `keyword` 模式的 BM25 sigmoid 归一化陡峭度。                                                     |
| `consolidation.rules.recount_interval_seconds` | int    |   `86400` | episode 计数器全量重统计的兜底间隔。                                                             |

### 13.4 `tasks`

| 配置项                               | 类型 | 代码默认 | 说明                         |
| ------------------------------------ | ---- | -------: | ---------------------------- |
| `consolidation.tasks.enabled`        | bool |   `true` | 是否生成中断任务恢复卡片。   |
| `consolidation.tasks.idle_seconds`   | int  |   `1800` | 会话被视为中断前的空闲阈值。 |
| `consolidation.tasks.max_per_window` | int  |      `2` | 每窗口任务处理上限。         |

### 13.5 `profiles`

| 配置项                                          | 类型 | 代码默认 | 说明                                          |
| ----------------------------------------------- | ---- | -------: | --------------------------------------------- |
| `consolidation.profiles.enabled`                | bool |  `false` | 是否生成实体 persona/profile 页面；默认关闭。 |
| `consolidation.profiles.min_mentions`           | int  |      `3` | 实体至少需要的事实记忆提及次数。              |
| `consolidation.profiles.min_evidence`           | int  |      `2` | 从候选转为 profile 所需的不同支撑证据数。     |
| `consolidation.profiles.max_memories`           | int  |     `50` | 每个实体使用的最大证据记忆数。                |
| `consolidation.profiles.max_entities_per_round` | int  |     `10` | 每轮最多处理的实体数，用于限制 LLM 成本。     |

生成开关是 `consolidation.profiles.enabled`，检索注入开关是 `memory.include_profiles`，两者不能互相替代。

## 14. `plugins`

`plugins.agentstore` 是 OpenCode/zl 插件的统一运行时配置，由插件直接读取，API 服务不消费。修改后写入 `~/.agentstore/config.yaml`；YAML 不存在或无法解析时按空配置处理，此时仍会读取 `~/.agentstore/.mem0/settings.json`，再回退到旧 `~/.mem0/settings.json` 作为逐键回退。

```yaml
plugins:
  agentstore:
    capture_every: 10
    global_search: true
    default_scope: project
    artifact_capture: true
    artifact_ignore_paths:
      - /tmp/opencode
    opencode: # 仅 OpenCode 宿主覆盖
      artifact_capture: false
    zl: # 仅 zl 宿主覆盖
      capture_every: 5
```

| 键                                                    | 类型    | 默认值                                                                 | 说明                                                                          |
| ----------------------------------------------------- | ------- | ---------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| `plugins.agentstore.capture_every`                    | int     | `10`                                                                   | 每缓冲多少个用户消息触发一批自动提炼。                                        |
| `plugins.agentstore.global_search`                    | bool    | `true`                                                                 | 自动召回是否跨当前用户全部项目；`false` 仅检索当前项目。                      |
| `plugins.agentstore.default_scope`                    | string  | `project`                                                              | 工具未显式传 `scope` 时的默认范围：`project`、`session` 或 `global`。         |
| `plugins.agentstore.compaction_min_interval_seconds`  | int     | `1800`                                                                 | 同一会话两次自动 compaction 摘要写入/召回的最小间隔；`0` 禁用节流。           |
| `plugins.agentstore.auto_recall_min_interval_seconds` | int     | `60`                                                                   | 同一会话两次自动 prompt/resume/错误召回的最小间隔；`0` 禁用节流。             |
| `plugins.agentstore.artifact_capture`                 | bool    | `true`                                                                 | 是否自动归档项目外文档/图片；显式 `save_artifact` 工具不受影响。              |
| `plugins.agentstore.artifact_ignore_paths`            | list    | `[]`                                                                   | 自动捕获跳过的路径；支持 `~`，相对路径相对启动/会话目录，按路径边界前缀匹配。 |
| `plugins.agentstore.artifact_extensions`              | list    | `[md, markdown, pdf, pptx, docx, html, htm, png, jpg, jpeg, txt, svg]` | 覆盖自动捕获的后缀白名单；前导点会去掉并按小写去重。                          |
| `plugins.agentstore.opencode` / `.zl`                 | mapping | 空                                                                     | 按宿主覆盖上面的标量键；嵌套对象不当作设置值。                                |

合并优先级从低到高为：旧 `~/.mem0/settings.json` 逐键回退 < `~/.agentstore/.mem0/settings.json` < 共享 `plugins.agentstore` < 宿主覆盖 `plugins.agentstore.opencode`/`.zl`。插件 options（如 `artifactCapture`、`artifactIgnorePaths`、`artifactExtensions`）只针对 artifact 相关项：`artifactCapture: false` 或 `artifact_capture: false` 任一成立即关闭；`artifactExtensions` 优先于 `artifact_extensions`；`artifactIgnorePaths` 与 `artifact_ignore_paths` 取并集。`capture_every`、`default_scope` 和节流项每次操作重新读取；`global_search`、`artifact_capture`、扩展名和忽略路径在插件启动时读取，修改后需重启 OpenCode/zl。

`AGENTSTORE_CONFIG` 可覆盖 `config.yaml` 路径；`AGENTSTORE_SETTINGS` 可覆盖插件 JSON 设置路径（设置后不再读取旧 `~/.mem0/settings.json`），也用于测试注入。

## 15. 兼容键与内部生成字段

- `sync.opencode_url`：legacy 单 OpenCode target；新配置使用 `sync.targets`。
- `consolidation.redaction.enabled`：旧脱敏开关；新配置使用顶层 `redaction.enabled`。
- `history_db_path` 和 mem0 `version`：不写入 YAML。`version` 由 AgentStore 构建 mem0 配置时内部生成；`history_db_path` 留给 mem0 默认值，落在 `MEM0_DIR`（默认 `~/.agentstore/.mem0`）下的 `history.db`。
- LanceDB 的 `local_mirror_enabled`、`local_mirror_path`、`local_mirror_max_bytes` 当前只是构造函数参数，不在 YAML 注册 Schema 中，不能作为已支持的配置键使用。

修改配置后，先重启服务，再运行 `agentstore doctor` 检查 endpoint、凭证、embedder 和 bucket 连通性。
