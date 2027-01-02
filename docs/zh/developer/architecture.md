# AgentStore 架构

> Version: 0.0.3 | 本文档与代码严格对齐——每个模块、端点和前缀都可以在仓库中核实。

## 1. 它是什么

AgentStore 是 **面向 AI agent 的记忆即服务（Memory-as-a-Service）**：agent 的记忆、会话和产物被持久化到**你自己的对象存储 bucket**（数据主权），并通过四个界面提供——`agentstore` CLI、REST API、MCP 服务器和 OpenCode 插件。关键的设计约束是：**对象存储是权威持久化层**（无外部数据库）。本地状态是可丢弃的：默认开启的 LanceDB 读取镜像位于 `~/.agentstore/vector-mirror`，缓存远端版本；mem0 的本地状态统一收拢在 `~/.agentstore/.mem0/`，其中 SQLite 历史 `history.db` 作为按节点的审计状态，`config.json` 保存 mem0 匿名 ID。

## 2. 进程拓扑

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

- **单进程**：uvicorn 提供 `api_server:app`（127.0.0.1，默认 8080）；lifespan 会启动 MCP 挂载（`/mcp`）、sync_service 和 consolidation_service。
- **两种管理模式**：daemon（`agentstore start`，setsid + pid 文件）或 systemd（`agentstore service install`，在 Type=simple 下前台运行 `serve`）。`service install` 是幂等的，并会自行判断全新安装还是升级：它会写入带标记的 unit，升级时保留现有 unit 的端口，重启已经处于活动状态的服务，并在全新安装时仅当凭证已填写才立即启动（否则只 enable 以便下次启动——避免占位凭证导致的 StartLimit 崩溃循环）。`setup --write` 会自动串联到它；`install.sh` 在升级时刷新 unit；`uninstall --write` 则将其移除。
- **双 bucket 模型**：通用 bucket 存放一切（记忆元数据、会话、产物、知识原文、游标、锁）；向量后端只存放向量（同桶共置的 `s3://bucket/vectors/` 或独立的向量 bucket）。

## 3. 核心子系统

**记忆生命周期**——下述子系统的端到端全景：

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

逐层转换——来源、阶段与原则：

| 层       | `type`         | 转换来源                                                               | 阶段                                    | 原则                                                                                                                                                                                                          |
| -------- | -------------- | ---------------------------------------------------------------------- | --------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 原始会话 | （非向量）     | OpenCode 消息流                                                        | 实时同步                                | 不做转换——零转换存储；为下游一切提供 `refs` 锚点                                                                                                                                                              |
| 语义     | `auto_capture` | 由插件缓冲的用户消息（整批）                                           | 写入时（`capture_every` 阈值，默认 10） | mem0 的 LLM 从该批中抽取事实/偏好/决策，`infer=true`                                                                                                                                                          |
| 语义     | `memory`       | `mem add`（用户/agent 发起，`import opencode` 历史）                   | 写入时                                  | 同上；逐字模式跳过 LLM 并存储原始文本                                                                                                                                                                         |
| 知识     | `knowledge`    | `import docs` 文档                                                     | 写入时                                  | 默认逐字分块（零 LLM），或 `infer` 蒸馏                                                                                                                                                                       |
| 情节     | `episode`      | 已完成会话的完整记录（export.json——**不是**语义记忆！）                | 整合空闲窗口                            | LLM 审阅整个会话 → 目标/结果/教训；hash + `prompt_version` 幂等                                                                                                                                               |
| 规则     | `rule`         | 情节聚类（跨情节共性）**以及** auto_capture 聚类（跨会话用户工作模式） | 情节 pass 之后立即                      | 嵌入聚类 → 三道确定性闸门（同场景 / 互为邻居 / 罕见锚点 4-gram 重叠，DF≤max(min_cluster, 5%·N)）→ 每簇至多 1 次 LLM 泛化；指纹未变的合并零 LLM。auto_capture 聚类使用 `DIRECTIVE_PROMPT` 且要求 ≥2 个不同会话 |
| 任务卡   | `task`         | 中断的会话（未完成的 todo + 30 分钟静默）                              | 任务 pass                               | `goal`/`current_step` 必填；`pending` 从 todo.json 确定性读取（零 LLM）；完成后卡片自动删除                                                                                                                   |

关键结构事实：**情节是从会话记录蒸馏而来，而不是从语义记忆蒸馏而来**——`auto_capture` 与情节是两条并行的蒸馏路径（实时碎片 vs. 离线审阅），彼此独立。

不属于任何单一模块的横切事实：

- **类型纪律**：`add_messages`（`memory_service.py`）默认 `type=memory`；
  调用方可通过 `request_metadata` 覆盖 `type`（插件自动捕获使用
  `auto_capture`）；内部键（`session_id`、`refs`）受保护，不允许覆盖。
  裸 CLI 写入会归组到 `manual-adds-{YYYYMMDD}-{device_id}` 会话
  （每机器后缀用于在共享同一 bucket 的多设备间隔离聚合）。
- **自动捕获内部机制**（`plugins/opencode/opencode-mem0.ts`）：
  `extractUserText` 保留非合成文本部分，`<10` 个字符的会被跳过；
  `flushCapture` 在缓冲区达到 `loadCaptureEvery()`
  （`config.yaml` 的 `plugins.agentstore.capture_every`，默认 10，每次检查都重新读取；`~/.agentstore/.mem0/settings.json` 与旧 `~/.mem0/settings.json` 回退）时触发，
  以及在 `experimental.session.compacting` 时触发（记录 `flush_reason`）；发送即忘、
  静默捕获异常——服务宕机永不阻塞对话。
- **再蒸馏**：`_pending_sessions` 比较会话 `updated` 时间戳
  以及 `prompt_version`（开销小——无需下载 export.json）；再蒸馏会先删除旧的
  情节（审计事件 `replaced`；该非原子窗口是被接受的设计取舍），然后重新读取完整记录并写入新的。
- **Stat+ETag 读取缓存**（`agentstore/storage/read_cache.py`）：小型 JSON/文本对象（sync cursor、consolidation state、usage state）按进程缓存，并用 `HEAD`（ETag + size）校验；仅首次读取或对象变化时才 `GET`。本地写入会更新/失效缓存，因此空闲轮询不再传输 body，但仍支付一次轻量 HEAD 请求。大对象（session export、artifact、hash sidecar）不进入文本缓存。
- **召回**：所有 `type` 共用一个统一的向量集合；语义
  注入通道与类型无关（规则在存储文本中由 `compose_rule_text` 烘焙了 `[Rule]`/`[Pitfall Rule]`/`[Troubleshooting Rule]`
  前缀），而任务卡则完全绕过搜索，走
  确定性的 `scene` 通道。

### 3.1 MemoryService（`agentstore/memory_service.py`）

mem0 引擎之上的统一门面：

- **身份归一化**：只有一个规范命名空间（`identity.user_id`）；其他 user_id 会被归一化，同时保留 `metadata.origin_user_id`。
- **双轨召回**：精简召回（插件原始捕获的消息位于 `recall/{uid}/{sid}/messages.json`）与完整会话备份（sync 的 export.json）；`get_session_history` 依次读取 recall → sessions。
- **启动护栏**：embedder 身份检查（`vectors/_meta.json`，按后端区分键——向量只能在各自模型的语义空间内比较）；针对两种最高频启动失败（NoSuchBucket、fastembed 缺失）给出可操作的错误翻译。
- **写路径闸门**：迁移锁（409 "migrating"）和墓碑（"config expired"）防止迁移窗口内的静默写入分裂。
- **精确去重防御**：mem0 自带的 MD5 去重只覆盖语义 top-10 窗口，因此窗口之外的相同文本会被写入两次。服务因此 (a) 在每次对话式 `add_messages` 之后清扫精确哈希重复（保留最早者，响应中返回 `duplicates_removed`；知识分块导入豁免——跨文档的相同分块是合法的来源），以及 (b) 按内容哈希对搜索结果去重（最高分胜出）以隐藏历史遗留重复。
- **列表排序与上限**：`get_all_memories` 按 `created_at` 升序排列（最新的在最后——CLI 底行即最新）并最多读取 `memory.list_top_k`（默认 10000；mem0 自带的默认值 20 会静默截断）。
- **会话级联删除**：`delete_session` 删除 `metadata.session_id==sid` 的记忆（含情节/任务），其 refs 指向 `/{sid}/` 对象或已删除记忆 id（引用情节的规则）的记忆，所有 `recall/{uid}/{sid}/` 和 `sessions/{uid}/{sid}/` 对象，以及 `sync/cursor.json` + `consolidation/state.json` 中的 sid 条目。
- 自动生成的会话 id 是 `manual-adds-{YYYYMMDD}-{device_id}` 形式的每日聚合（见上文类型纪律）；传统的按调用 `session-{ts}-{uuid8}` 格式已退役——仅秒级精度的时间戳可能碰撞并覆盖共享的 recall 对象。

### 3.2 配置中枢（`agentstore/llm_client.py` `AgentStoreConfig`）

- 查找链：`$AGENTSTORE_CONFIG` > `~/.agentstore/config.yaml` > `./config.yaml`。
- 从进程环境进行 `${VAR}` 递归替换；`env:` 段注入到 `os.environ`（setdefault）；凭证链：`--exports` > `~/.agentstore/exports`（开发者通道）> 配置字面量（最终用户路径）。
- `build_mem0_config()` 生成 mem0 引擎配置（vector_store / llm / embedder）。

### 3.3 存储层（`agentstore/storage/`）

- 两个实现：`S3FileStorage`（boto3，MinIO/EOS/S3 兼容）和 `LocalFileStorage`（测试/演示），位于同一个 `FileStorage` 抽象（open/store/list/delete/exists）之后。
- **并发原语**：`put_if_absent`（S3 If-None-Match / 本地 O_EXCL）、`read_with_etag` + `put_if_match`（乐观 CAS）——这是整合的分布式锁与状态合并写入的基础；S3 的 `NoSuchKey` 统一翻译为 `FileNotFoundError`。

### 3.4 向量后端（`agentstore/vector_stores/`）

- **capabilities.py 声明表**：按后端限制（topK、元数据约束、距离度量），启动时校验；越界请求优雅降级（topK 夹取、元数据打包/截断）。
- **五个后端**：`lancedb_s3`（默认；S3 上的 LanceDB，前缀隔离，召回放大过滤，经由在 `payload_json` 上自动创建的 FTS 索引提供 `keyword_search` 的 BM25 通道——CJK 使用 ICU 分词器——馈入 mem0 的混合融合，优雅降级；`list()` 在空查询构建器上用 `.select()` 投影掉向量列，使全池扫描只读取 `id`+`payload_json`（生产环境 2026-12-03：在 21MB 表上每次扫描从 2.46GB → ~20MB；若 `.select()` 不受支持则回退到整列）；当 `table.stats()` 的 fragment 数超过 `optimize_on_open_fragments`（默认 20）时，会在打开时执行一次性优化，使长期空闲的设备无需等待 50 次提交节奏即可从尚未合并的 fragment 中恢复）、`mobilecloud`（topK≤30，元数据 ≤10 键/≤2048B）、`s3_vectors`（AWS，mem0 内建透传）、`aliyun_oss_vectors`（REST + OSS4 签名，topK≤500，mock 级）、`qdrant`（用于测试/开发的本地嵌入式后端；无向量 bucket 语义）。
- **注册**：memory_service 惰性地将 provider 注册进 mem0 的 VectorStoreFactory；embedder 身份护栏位于服务层，覆盖所有后端。

### 3.5 会话备份（`agentstore/sync_service.py`）

将会话备份到 bucket 的后台轮询器（跨设备恢复）：

- **多 agent serve 轮询**：配置中的 `sync.targets` 列表驱动轮询——每个 target 要么是 `{url, agent, directory}`（serve target），要么是 `{type: filesystem, path, agent}`（Codex rollout 导入）。`sync_targets` 属性会归一化该列表，并对传统 `sync.opencode_url` 字段保持向后兼容。任何暴露 opencode REST 协议（`/project`、`/session`、`/session/{id}/message` 等）的 agent 都可作为 target；opencode 和 zl 已测试。
- **每 target 的三级 serve 自治**：探测已配置的 URL → bootstrap 扫描 4096–4105（排除其他 target 已配置的端口——绝不占用）→ 为该 target agent（opencode 或 zl CLI）**bootstrap 一个长期运行的 serve** → 完全失败时指数退避（30s→10m 上限，自动恢复）。探针通过 `/global/health` **加上** `/path` 状态目录的应用名来验证身份（zl 等 opencode 家族的分支会返回完全相同的 health 载荷——曾经只做健康检查的探测接受了一个交叉接线的 target）。localhost target 只在其**已配置端口**上 bootstrap（已配置端口繁忙意味着拒绝并告警，绝不在别处静默重绑——动态扫描曾让一个 agent 占用了另一个 target 的 URL）。CLI 二进制通过 PATH 解析，回退到 `~/.opencode/bin`、`~/.zhanlu/bin`、`~/.local/bin`、`~/bin`（systemd unit 常携带最小化 PATH）。只停止自己的实例（本地 pid 记录 `~/.agentstore/opencode-serve{-idx}.json` + 针对 pid 复用的 agent+serve 命令行再验证；agentstore 停止时回收；被杀时自愈；每轮轮询回收僵尸子进程）。
- **目录发现**：`sync.directory: auto` 通过 `GET /project` 列出所有项目并逐个同步；也支持单目录模式。
- **每 target 增量游标**：`sync/cursor-{idx}.json`（idx=0 → `cursor.json`，向后兼容）跟踪每会话的 `updated` 时间戳 + `project_id`（git 项目身份，跨设备唯一）+ `directory` + 消息数 + 检查点 `seq` + 每消息内容 `hashes` + `snapshot_at`；export 信息携带 `source_agent`（opencode / zl，供恢复时做 CLI 路由）。
- **检查点+增量记录布局**：`sessions/{uid}/{sid}/` 存放 `export.json`（检查点——与 opencode 导出同构的完整快照，零转换恢复）、`meta.json`（`{checkpoint_seq}`）、`info.json`（会话信息叠加层，KB 级，在增量刷新时刷新），以及 `deltas/{seq:08d}-{msgid}.json`（每消息增量，按 msgid 后来居上），外加 todo/diff 镜像。活跃轮次只将哈希变化的消息作为增量刷新；只有当会话静默达 `sync.export_quiet_seconds`（默认 120s）或最后一个检查点超过 `sync.export_max_staleness_seconds`（默认 1800s——为永不静止的会话限定备份滞后；`quiet_seconds=0` 恢复传统的每次变更行为）时才触发完整检查点重写。一次检查点写入会存储 export.json + meta.json，然后删除被取代的增量（逐对象、非事务——写入中途死亡留下的 meta.json 保守地保留较新的增量）。所有读取方通过 `session_export.assemble` 组装检查点→增量→信息叠加层（会话 API、export CLI、整合、`get_session_history`）。
- **跨平台恢复**：`agentstore backup` 通过所有已配置的 target 将项目会话上传到 S3；`agentstore restore --all` 按 **projectID**（而非目录路径）匹配会话——同一个 git 仓库在 Linux/macOS/Windows 上计算出相同的 projectID，从而实现真正的跨平台恢复。恢复会从 `export.json` 的 `source_agent` 字段检测源 agent，并路由到正确的 CLI 导入（`opencode import` / `zl import`）。恢复前会比较本地与备份的消息数：本地更多则跳过（`restore` 报告 "skip, local newer"），备份更多则恢复，并将 `export.json` 的 `directory` 改写为本地路径。非 git 项目回退到目录路径匹配。

### 3.6 整合（`agentstore/consolidation_service.py`）

在空闲时间将会话蒸馏为结构化经验：

- **蒸馏流程**：会话 → 情节（目标/结果/教训）→ 规则（跨情节泛化**以及**跨会话工作模式指令）；另有一条独立的会话 → 任务分支（为中断工作准备的续接卡片——从会话活动/todo 状态检测，**不**由规则派生）。
- **分布式协调**：按会话锁（`consolidation/locks/{sid}.json`，S3 条件写，TTL 600s 并支持崩溃接管），state.json 的 CAS 合并写入（多设备安全），进程内 asyncio.Lock 串行化手动/空闲路径。
- **各 pass**：`_consolidate_one`（对一个会话做 LLM 审阅 → 情节）、`_rules_pass`（情节→规则：三种极性 positive/warning/recovery；针对话题结块的三道确定性闸门——同场景、互为邻居、罕见锚点 4-gram 重叠；指纹幂等，零 LLM 合并）、`_directives_pass`（auto_capture→规则：从 ≥2 个会话的 `type=auto_capture` 记忆聚类出反复出现的用户工作模式；使用 `DIRECTIVE_PROMPT` 做 LLM 分组 + 泛化；source=`consolidation-directive`；成员重叠 ≥ max(3, 60%) 时吸收复用现有条目以对抗同义再泛化，原始聚类指纹记录在 `alias_fps` 中以实现幂等；由一个 `auto_capture` 计数器把关，其维护方式与规则闸门的情节计数器完全相同——见下文）、`_tasks_pass`（通过 30 分钟空闲 + 未完成 todo 检测中断 → 续接卡片；完成后自动删除），以及 `_profiles_pass`（从累积事实生成实体画像页；默认关闭）。
- **计数器把关的池获取**：规则闸门和指令闸门都通过维护的按设备计数器（`ep_count_by_device`、`ac_count_by_device`）估算增长。情节计数器由按会话的整合折叠（每次 pass 加上自身 `created` 计数）加上由 `MemoryService` 触发的 `register_episode_delta_hook` 删除钩子供给；auto_capture 计数器由 `register_auto_capture_delta_hook` 供给，由 `MemoryService` 在 auto_capture 写入（add 路径根据请求元数据类型递增）和删除（删除前探测）时触发。周期性的 `count_rows` 谓词下推重算会自我纠正漂移并初始化旧状态文件；只有当 `est - baseline >= min_cluster` 时才获取完整池，且 baseline 只在某次 pass 实际执行时前进。关闭闸门的空闲轮次执行**零**次池扫描。
- **任务指纹预检查**：`_tasks_pass` 在每个终态结果（`no_todo` 标记、完成 `done`、快照成功）旁记录 `cursor_updated`（sync 游标的每会话 `updated` 时间戳）；自上次评估以来游标未移动的会话会在获取分布式锁**之前**被跳过，从而消除空闲抖动此前对 190 会话同步游标产生的每轮约 570 次锁 `open+remove` 操作。`in_progress` 卡片永不跳过；失败永不记录指纹。
- **空闲循环指数退避**：连续无工作的轮次会以指数方式增长睡眠间隔（`interval·2^streak`，上限为 `consolidation.idle_backoff_max_seconds`，默认 600s）；任何 sync 游标活动变化都会在循环层面重置 streak，因此活跃期保持基础间隔。
- **规则重写语义**：增长的簇会重写其规则（删除旧向量条目，以合并的 refs 重新添加——零 LLM）。退役的状态指纹被标记为 `status=superseded`（+`superseded_by`），绝不按键删除，因为 CAS 合并写入是并集语义，只有键的**值**会传播（与任务 `done` 标记同一模式）；删除失败是 fail-closed（不重新添加，保留 donor 供下一轮），因此规则副本不会累积重复。状态条目是**精简的**（`{rule_id, member_ids, prompt_version, polarity, created_at}` 加上惰性添加的 `status`/`superseded_by`/`alias_fps`）——donor 的 `text`/`topic`/`refs` 会在任何破坏性步骤前按 `rule_id` 从 mem0 重新获取（重新获取失败则推迟合并，fail-closed）。规则条目经由并集 CAS 持久化在拆分文件 `consolidation/rules-state.json` 中；一旦拆分落地，主 `state.json` 会写入 `rules: {}`（保留我们加载与 CAS 之间由旧版本设备写入的条目——它们会在下一轮被排空），且 `_load_state` 会永久地重新排空传统主 `rules` 键（旧版本设备可能重新填充它），指纹冲突时以拆分副本为准。降级时（新版本清空 `rules: {}`，旧设备加载），旧设备会通过存储去重重新注册现有规则——有抖动但无重复。`agentstore consolidate gc` 通过独立的 CAS 读-改-写对**两个**状态文件清理 superseded/404 悬空的状态条目（默认 dry-run）。
- **重试上限**：每个会话至多 `max_retries=3`；永久失败的会话可通过 `POST /consolidate/retry` 保持可重试。
- **写入与 LLM 出口脱敏（可选，默认关闭）**：`redaction.enabled`（兼容旧别名 `consolidation.redaction.enabled`）会在写入记忆前以及所有 LLM 调用（mem0 提炼、打标、整合）前，用带类型的占位符遮蔽凭证（`agentstore/redaction.py` 中 8 个有序类别：私钥 / URL 凭证 / cookies / bearer+JWT / API 密钥 / 邮箱 / 长数字 / 高熵 ID）。原始会话/知识证据对象保持逐字，refs 仍能精确追溯到源文。

### 3.7 知识记忆（`agentstore/knowledge.py`）

文档 RAG：**默认逐字分块**（infer=False，零 LLM，导入免费）；原文按**内容寻址**存于 `knowledge/{uid}/{md5(content)}-{basename}`（来自不同目录的同名文件永不互相覆盖；任何内容变化 = 新的 `doc_id`、一次全新的完整导入，旧版本保留为孤儿——物理垃圾回收被推迟）；经由 `knowledge/{uid}/_index/{doc_id}.json` 清单 + 每分块哈希实现幂等；`knowledge get <source>` 按逻辑名解析最新的清单；可选 `--infer` 用于 LLM 蒸馏。

### 3.8 规则 / 情节 / 任务 / 迁移

- `rule.py`：必需 schema（rule/polarity/refs/topic）；确定性极性解析（混合簇 = 恢复路径）；全局规则锁。
- `episode.py`：情节 schema（goal/outcome/lesson/refs），带优雅降级。
- `task.py`：续接卡片（goal/current_step 必填，仅在有事证时才有 blocker，pending 从 todo.json 确定性读取）；`GET /tasks/active?scene=` 读取接口；插件在首条消息时注入中断任务。
- `migrate_service.py`：向量后端迁移——锁（TTL 1800s + 宽限 + embedder 身份硬检查）→ 复制 → 自动粗校验 → 墓碑；`migrate verify`（粗/全只读，退出码）；载荷归一化 + 1e-6 向量容差 + 感知截断的子集比较。`migrate reembed`：在同维度 embedder 模型切换后（例如 gte-large → multilingual-e5-large）就地重新嵌入——dry-run 计划、服务必须停止探测、批处理 `update` 保留 id/载荷、`vectors/_meta.json` 身份刷新、可幂等重跑；默认 fastembed 模型为 `intfloat/multilingual-e5-large`（多语言；在中文召回上实测以 7-0-3 胜过 gte-large）。

### 3.9 REST 网关（`api_server.py`，36 个端点）

带 curl 示例与坑点的用户面向端点参考：[`docs/zh/user/api.md`](../user/api.md)。`/docs` 从 vendored 资源（`agentstore/static/swagger-ui/`，无 CDN 依赖）提供 Swagger UI；`/redoc` 已禁用。

- **Mem0 v3 兼容子集**：`POST /v3/memories/{,/add/,/search/}`、`GET/PUT/DELETE /v1/memories/{id}`、`DELETE /v1/memories/`（用户全量，或按 `app_id`/`run_id`/`agent_id` 限定）、`/v1/memories/{id}/history/`、`/v1/entities/`、`/v1/ping/`、`/v1/event/{event_id}/`（异步回执）。
- **会话**：`GET /sessions`、`/sessions/{sid}`（recall→sessions 回退）、`DELETE /sessions/{sid}`（级联：记忆/对象/游标）、`/sessions/{sid}/episodes`、`POST /sessions/{sid}/messages`（导入器路径；可选 `session_created_at`/`session_updated_at` 携带源端真实时间，使导入时间不被记为会话创建时间）。
- **备份**：`POST /backups`（CLI 以 `agentstore backup` 暴露）、`GET /backups`、`GET /backups/{sid}`；恢复：`POST /sessions/restore`（带 projectID 匹配/路径重映射/消息数保护）。
- **知识/产物**：`POST /knowledge/docs`、`GET /knowledge/docs{,/content}`；`POST /artifacts{,/upload}`、`GET /artifacts{,/{id},/{id}/content}`、`PATCH /artifacts/{id}`、`DELETE /artifacts/{id}`（O(1) `_index` 指针解析；multipart 直传 S3，无 base64 膨胀；删除不级联）。
- **治理**：`GET /consolidate/status`（带实时进度）、`POST /consolidate/trigger`（异步触发）、`POST /consolidate/retry`、`POST /consolidate/gc`、`GET /tasks/active`、`GET /health`、`GET /usage`。
- MCP 挂载于 `/mcp`（streamable HTTP）；上游错误变为 502+JSON（绝无裸 500）；迁移闸门返回 409。

### 3.10 MCP 服务器（`mcp_server.py`）

10 个工具（`@server.tool`）：`add_memory` / `search_memory` / `get_memory` / `delete_memory` / `get_all_memories` / `save_artifact` / `get_artifact` / `list_artifacts` / `get_session_history` / `get_knowledge_doc`——面向任意 MCP 客户端（Claude Code 等）的通用界面。

### 3.11 CLI（`agentstore_cli/`）

- **命令组**：`mem`、`embedder`、`art`、`knowledge`、`import`（opencode/zl/codex/docs）、`consolidate`、`migrate`、`storage`、`session`、`service`、`kmem`、`plugin`，外加普通命令 `backup`/`restore`/`usage`/`doctor`/`setup`/`uninstall`/`version`/`start`/`stop`/`restart`/`status`/`logs`/`serve`。
- **daemon.py**：daemon 生命周期（pid/端口/日志文件）、凭证合并、三级 `stop`（pid → 拒绝杀 systemd → 端口反查回退）、`status` 端口回退、启动时 MCP URL 漂移自愈。
- **client.py**：轻量 REST 客户端；URL 解析链（`--url` > `$AGENTSTORE_URL` > 端口文件 > 8080）；默认 30s 请求超时；推断密集型命令选择 600s。

### 3.12 OpenCode 插件（`plugins/opencode/opencode-mem0.ts`，TypeScript）

- **捕获**：`chat.message` 钩子缓冲每条用户消息，并每隔 `capture_every` 条消息（默认 10，`config.yaml` 的 `plugins.agentstore`；发送即忘，失败时静默）提交累积的批次用于蒸馏；剩余缓冲在 `experimental.session.compacting` 时刷新；`tool.execute.after` 为项目内写入记录产物事件，否则仅对项目外、非 Git 仓库且命中扩展名白名单的文件保存产物副本（忽略路径跳过）；`tool.execute.before` 阻止对 MEMORY.md 的写入。压缩侧摘要写入与召回搜索按会话节流（`compaction_min_interval_seconds`，默认 1800；相同摘要去重）；自动消息/resume/错误召回按会话节流（`auto_recall_min_interval_seconds`，默认 60）。显式记忆工具调用不受这些自动操作闸门限制。
- **注入**：首消息系统上下文（记忆数、top 记忆、三种规则前缀、中断任务、范围指引）；transform 钩子是幂等的。
- **健壮性**：服务不可达时静默降级；端口解析 `$AGENTSTORE_URL` > 端口文件 > 8080。
- 无需 `MEM0_API_KEY`（自托管语义；回退到 `agentstore-local` 占位符）。

## 4. Bucket 数据布局

| 前缀                                                 | 内容                                                                                                 | 写入方                  |
| ---------------------------------------------------- | ---------------------------------------------------------------------------------------------------- | ----------------------- |
| `recall/{uid}/{sid}/messages.json`                   | 插件原始捕获的消息                                                                                   | api_server（插件 POST） |
| `sessions/{uid}/{sid}/`                              | `export.json` 检查点 + `meta.json` + `info.json` + `deltas/`（+todo/diff）——完整会话备份（恢复来源） | sync_service            |
| `sync/cursor.json`                                   | 同步游标（updated/project_id/directory/count/seq/hashes/snapshot_at）                                | sync_service            |
| `knowledge/{uid}/…`                                  | 知识原文 + `_index` 指针                                                                             | knowledge               |
| `artifacts/…`                                        | 产物文件 + `_index`                                                                                  | api_server              |
| `vectors/` + `vectors/_meta.json`                    | lancedb 表 + embedder 身份（按后端）                                                                 | mem0/vector_stores      |
| `consolidation/{state.json,rules-state.json,locks/}` | 蒸馏器状态机 / 拆分规则状态 / 按会话锁（情节存于向量集合）                                           | consolidation_service   |
| `migration/{lock.json,migrated.json}`                | 迁移锁 / 墓碑                                                                                        | migrate_service         |
| 统一向量集合（`type=…`）                             | 会话记忆 / 情节 / 规则 / 任务 / 知识，位于同一张表                                                   | mem0                    |

## 5. 关键设计决策

1. **对象存储作为权威持久化层**：零外部数据库，完全的数据主权；本地镜像/历史状态是可丢弃的。代价是一致性必须通过条件写/CAS/锁重建（封装在存储层中）。
2. **五层记忆模型**：会话（精简召回，完整保真）/ 语义（LLM 蒸馏）/ 知识（默认逐字）/ 规则（三种极性，确定性闸门）/ 任务（续接卡片）——逐级蒸馏，可独立召回。
3. **确定性优先**：规则生成、任务卡和去重都是确定性的（锚点 ngram 重叠、指纹哈希、todo.json 读取）；LLM 仅用于语义蒸馏——成本可控，结果可复现。
4. **零配置收敛**：sync 的三级自治、`directory: auto`、`opencode_url` 隐藏在默认值之后——用户唯一剩下的决策是 `sync.enabled`。
5. **处处优雅降级**：插件在服务宕机时静默降级；缺失的模型权重、缺失的 bucket 和端口漂移都以可操作的指引呈现，而非原始 traceback。
