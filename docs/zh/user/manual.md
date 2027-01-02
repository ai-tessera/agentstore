# AgentStore 用户手册

> 版本：0.0.3。面向终端用户 —— 一切操作都通过 `agentstore` CLI 完成。

## 1. 它是什么

一个**为你的 AI Agent 提供云端记忆的底座** —— 记忆、会话和产物都存放在**你自己的对象存储 bucket** 里。数据归你所有；换机器只需一条命令即可恢复。接入 OpenCode 后，Agent 会自动记住经验教训，被中断的任务会重新浮现，每个会话都会被备份。

## 2. 记忆如何运作

六种记忆、两条时间线、一个统一召回面。

### 2.1 六种记忆

| 种类           | 来源                                                                                  | 可用时机       |
| -------------- | ------------------------------------------------------------------------------------- | -------------- |
| `memory`       | 你保存的事实（`mem add`），或 Agent 通过其工具保存的内容                              | 立即可用       |
| `auto_capture` | OpenCode 插件分批提炼的用户消息                                                       | 立即可用       |
| `knowledge`    | 由 `agentstore import docs` 生成的文档分块                                            | 立即可用       |
| `episode`      | 一个会话被提炼为 goal / outcome / lesson                                              | 空闲期整合之后 |
| `rule`         | 跨 episode 的泛化经验，带 `[Rule]` / `[Pitfall Rule]` / `[Troubleshooting Rule]` 前缀 | 整合之后       |
| `task`         | 中断工作的续接卡片；工作完成后自动删除                                                | 整合之后       |

### 2.2 两条时间线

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

实时写入在几秒后即可被搜索到。离线提炼会重新读取**完整的会话记录**（而非已经提炼过的记忆），因此 episode 不依赖 auto-capture 恰好捕获了什么。一个会话一旦新增消息，就会从头重新提炼（旧 episode 被替换，并记录审计日志）；提升提炼器的 prompt 版本会触发全量重新提炼。

### 2.3 记忆何时加入对话

| 时机                                  | 注入的内容                                                                                            |
| ------------------------------------- | ----------------------------------------------------------------------------------------------------- |
| 会话的第一条消息                      | 先验上下文块：记忆计数、热门记忆、规则、被中断任务的续接卡片                                          |
| 消息（按会话节流）                    | 最多 5 条相关记忆（`Relevant memories`），每个 `auto_recall_min_interval_seconds`（默认 60s）最多一次 |
| 任务卡片                              | 确定性注入 —— 只要匹配当前项目 + 分支场景就始终注入                                                   |
| 每第 5 条消息                         | 提醒 Agent 自行保存新的决策                                                                           |
| 消息中出现 “remember / recall / 记住” | 显式的保存 / 搜索提示                                                                                 |

### 2.4 调优

- **批大小**：`~/.agentstore/config.yaml` 的 `plugins.agentstore.capture_every`（默认 10，实时生效 —— 无需重启；`~/.agentstore/.mem0/settings.json` 与旧 `~/.mem0/settings.json` 仍逐键回退）。剩余的缓冲消息会在上下文压缩前冲刷；进程退出时未冲刷的余量（< N 条）会丢失，整合是兜底手段。
- **自动操作节流**：`plugins.agentstore.compaction_min_interval_seconds`（默认 1800）与 `plugins.agentstore.auto_recall_min_interval_seconds`（默认 60），0 表示禁用节流。compaction 闸门限制压缩前 `session_state` 摘要写入（相同摘要还会去重）以及压缩时召回搜索；自动召回闸门限制普通消息、resume 和 bash 错误召回搜索。显式 `add_memory`/`search_memories` 不受节流影响。
- **artifact 自动捕获**：插件在写文件工具完成后，项目内文件只记录 `artifact_event` 记忆；项目外的文档/图片默认自动归档为 artifact（同路径 60 秒防抖）。位于其他 Git 仓库内的文件不再自动捕获，避免在 A 仓库会话中编辑 B 仓库文件产生大量 artifact。可在 `config.yaml` 的 `plugins.agentstore` 中设置 `artifact_capture: false` 关闭自动捕获（显式 `save_artifact` 工具仍可用），或设置 `artifact_ignore_paths: ["/tmp/opencode", "~/scratch"]` 忽略指定路径（按路径边界前缀匹配、`~` 展开、相对路径相对启动/会话目录）；修改后需重启 OpenCode/zl。插件 options 还可调整 artifact 行为：`artifactCapture: false` 与配置 `artifact_capture: false` 任一成立即关闭，`artifactIgnorePaths` 与配置列表取并集，`artifactExtensions` 覆盖配置的扩展名列表。`~/.agentstore/.mem0/settings.json` 与旧 `~/.mem0/settings.json` 作为逐键回退继续可用；`plugins.agentstore.opencode` / `.zl` 可按宿主覆盖。
- **关闭空闲循环**：在 `config.yaml` 中设 `consolidation.auto: false`，然后在你想要跑一轮时手动执行 `agentstore consolidate trigger`。
- **会话备份节奏**：会话活跃期间，同步会逐消息写入增量；只有在静默 `sync.export_quiet_seconds`（默认 120 秒）之后，才会重写完整的会话记录检查点，最迟在 `sync.export_max_staleness_seconds`（默认 1800 秒）之后。设为 `sync.export_quiet_seconds: 0` 可恢复旧版的每次变更全量导出行为。
- **在记忆写入与 LLM 出口屏蔽凭证**（可选，默认关闭）：`redaction.enabled: true` 会在写入记忆前以及所有 LLM 调用（mem0 提炼、打标、整合）前，把凭证替换为带类型的占位符（私钥、URL 凭证、cookie、bearer/JWT、API key、邮箱、长数字、高熵 ID）。原始会话与知识源证据对象仍保持逐字，确保 refs 与回放精确可追溯。旧的 `consolidation.redaction.enabled` 仍然兼容。

### 2.5 本地状态与遥测

- **本地状态位置**：mem0 相关文件统一收拢在 `~/.agentstore/.mem0/`：`history.db`（按节点的审计历史，不是权威记忆数据）、`config.json`（mem0 匿名 ID 等）以及可能的 `migrations_*` 迁移锁目录；插件 JSON 状态（`settings.json`、`capture-buffer-*.json`、`categories_setup.json`）也放在同一目录。这些本地文件都可丢弃，权威数据在对象存储 bucket。旧版遗留的 `~/.mem0/history.db`、`~/.agentstore/history.db` 不会自动迁移；旧 `~/.mem0/settings.json` 与 `categories_setup.json` 仅在需要时作为只读回退读取；旧 `capture-buffer-*.json` 会在插件首次启动时迁移到新目录并删除旧文件（旧文件损坏时保留不动）。确认不再需要的旧历史库可手动删除。
- **遥测默认关闭**：AgentStore 在首次导入 mem0 前注入 `MEM0_TELEMETRY=false`（见 `config.yaml` 的 `env.MEM0_TELEMETRY`）；mem0 自身默认是开启的，所以必须由 AgentStore 显式关闭。需要排障或统计时可把 `env.MEM0_TELEMETRY` 或 shell 环境设为 `"true"`，重启服务后生效。
- **开启遥测的风险**：开启后 mem0 会向 PostHog（`us.i.posthog.com`）发送匿名使用事件，包含未加盐的 MD5 用户标识、匿名 UUID、系统指纹（OS/架构/Python 版本等）、collection/provider 等配置名以及来源 IP；不包含记忆正文、查询内容或文件路径，但仍可能暴露部署环境信息。私有化或敏感场景应保持 `"false"`。设 `MEM0_TELEMETRY_SAMPLE_RATE=0` 并不等于关闭：采样只丢弃普通事件，`mem0.init`、`$identify` 等生命周期事件仍会发送；要彻底关闭必须使用 `MEM0_TELEMETRY=false`。

## 3. 安装（无需 Python）

```bash
# Linux x86_64；macOS 请将 URL 和压缩包名中的平台改为 darwin-arm64
TAG=$(curl -fsSL --max-time 30 https://api.github.com/repos/ai-tessera/agentstore/releases/latest | grep '"tag_name"' | cut -d'"' -f4)
wget -c "https://github.com/ai-tessera/agentstore/releases/download/${TAG}/agentstore-${TAG#v}-linux-x86_64.tar.xz"
tar -xf agentstore-*-linux-x86_64.tar.xz && cd agentstore-*    # macOS: darwin-arm64 package
./install.sh                     # runtime + CLI + plugin + config template
vi ~/.agentstore/config.yaml     # storage.s3: bucket endpoint/AK/SK; llm.config: gateway URL + key
agentstore embedder prefetch     # fastembed weights only; custom embedder services skip this
agentstore setup --write --port auto  # merges OpenCode config + installs systemd service
                                      # Codex 用户改用：agentstore setup --agent codex --write --port auto
                                      # 同时使用 OpenCode + Codex：两条 setup 命令都执行
agentstore doctor
```

继续之前，请替换 `~/.agentstore/config.yaml` 中的 S3 和 LLM 占位凭证。可以直接复制
[附录 A](#附录-a完整配置示例)作为起点；全部配置项及默认值见[配置参考](conf.md)。

`agentstore embedder prefetch` 是一个独立、可续传的步骤，取代了首次服务启动时的隐式下载。当配置的 embedder 是自定义服务（`ollama`、`openai` 等）时，它是空操作；当已经存在完整的 fastembed 缓存时，它会跳过下载。要复用已有缓存：

```bash
agentstore embedder prefetch --cache-dir /data/fastembed-cache --check
```

在 `config.yaml` 中将同一目录设为 `env.FASTEMBED_CACHE_PATH`，让服务使用它。如果当前无法下载，对于 `fastembed` embedder，`agentstore setup --write` 将不会启动服务；请先运行 prefetch 命令再重新执行 setup。这样可以避免模型缺失时服务陷入崩溃循环。自定义 embedder 服务（`ollama`、`openai` 等）完全跳过此检查，因此没有 fastembed 时 setup 也能正常继续。首次下载可能需要几分钟，请等到出现
`fastembed model ready: <model>` 再继续。命令还会打印 `Cache` 和 `Snapshot` 路径，方便确认权重保存位置。

还没有 bucket？你可以在本地文件系统后端上试用（无需 bucket 凭证 —— 提炼 LLM 仍需配置）—— 参见 §7 部署拓扑（试用模式有数据丢失和无迁移的注意事项；生产环境 = S3）。

`setup --write` 会在受支持的主机上自动安装开机自启服务（Linux：systemd 用户单元；macOS：launchd LaunchAgent `~/Library/LaunchAgents/com.agentstore.server.plist`）：凭证已填写时服务立即启动；config.yaml 中仍是占位符时则仅启用（Linux：下次开机启动 —— 填写后运行 `systemctl --user start agentstore`；macOS：下次登录时加载 —— 填写后运行 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.agentstore.server.plist`）。没有受支持的服务管理器（容器环境）：改用 `agentstore start && agentstore doctor`。在 launchd 下，用 `launchctl kickstart -k gui/$(id -u)/com.agentstore.server` 管理（重启）—— 当服务由 launchd 管理时，`agentstore stop` 会拒绝并给出指引（KeepAlive 会把它重新拉起）。
Linux 的用户单元位于 `~/.config/systemd/user/agentstore.service`；安装后请用
`systemctl --user start|stop|restart|status agentstore` 管理，不要用 `agentstore start/stop`。如果希望开机后无需登录就启动服务，请执行
`loginctl enable-linger $USER`。setup 会保留已有的 `config.yaml`，并在合并 OpenCode 配置前创建带时间戳的 `opencode.json` 备份。

**端口**：`setup --write` 会自动选择一个空闲的本地端口（`--port auto` 为显式写法；`--port <p>` 固定为指定端口）。实际使用的端口记录在 `~/.agentstore/agentstore.port` 中；CLI、插件和 doctor 都从那里读取。若之后需要改动，请按以下顺序保持配置同步：

```bash
agentstore setup --write --port 9999   # rewrites service port, port file, and opencode MCP URL
systemctl --user restart agentstore
# Fully quit and restart OpenCode/zl so the plugin and MCP client reconnect.
agentstore doctor
curl -fsS "http://127.0.0.1:$(cat ~/.agentstore/agentstore.port)/health"
```

`agentstore service install --port <p>` 仍是一个底层选项，但它不能替代客户端重启。如果你的 shell 中导出了 `AGENTSTORE_URL`，请移除它或在改端口后更新它：它的优先级高于端口文件，只应用于原生 MCP 客户端。同时也要更新任何直接内嵌 `http://127.0.0.1:<port>/mcp/` 的原生 MCP 客户端。

安装输出（节选）：

```
=== AgentStore installation (portable runtime) ===
runtime → /home/you/.agentstore/runtime
CLI shim → /home/you/.local/bin/agentstore
plugin installed → /home/you/.agentstore/plugins/opencode
config template → /home/you/.agentstore/config.yaml
=== installation complete ===
```

如果 shell 找不到 `agentstore`，请把 CLI shim 目录加入 `PATH`：

```bash
export PATH="${HOME}/.local/bin:${PATH}"
```

`agentstore doctor` 健康时：

```
│ Credential exports (VECTOR_ACCESS_KEY) │ ✅ │ Set                            │
│ S3 endpoint                            │ ✅ │ http://localhost:9000      │
│ AgentStore service                     │ ✅ │ http://127.0.0.1:8081 (0.0.3)  │
│ LLM endpoint                           │ ✅ │ http://your-gateway/v1          │
│ fastembed dependency                   │ ✅ │ Installed                      │
│ S3 bucket (your-bucket)                │ ✅ │ Read/write ok                  │
```

最后做一次端到端写入/检索验收，覆盖 LLM 提炼、向量嵌入、S3 和向量检索：

```bash
agentstore mem add "我喜欢吃菠萝蜜"
# ✅ Stored 1 memories (id: <uuid>, session: manual-adds-<date>-<device>)
agentstore mem search "我喜欢吃什么水果" --top-k 2
# 第一条结果应为“用户喜欢吃菠萝蜜”。
```

macOS “未验证开发者”：`xattr -dr com.apple.quarantine ~/.agentstore/runtime`。

## 4. 日常使用

### 4.1 记忆（mem）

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

**标签**：记忆带有一个系统 `type`（memory/knowledge/episode/rule/task）以及自由形式的 `tags[]`。推断模式的写入会按批次自动推荐 1–3 个主题标签（由 LLM 完成，基于共享词表尽力而为）；通过 `--tags` / `mem tag` 手动设置的标签始终优先 —— 自动推荐会合并进来，绝不覆盖。逐字（verbatim）写入除非给出 `--tags`，否则不带标签。

接入 OpenCode 后你很少需要手动 `add` —— 插件会缓冲用户消息，并每隔 `plugins.agentstore.capture_every` 条消息（默认 10；例如在 `config.yaml` 中设为 `capture_every: 5`）提炼整批，并在上下文压缩前冲刷任何余量。

> 写入完全相同的文本绝不会产生重复：服务在每次写入后都会清扫精确哈希重复项（保留最早的一条，打印 `dedup: cleaned N duplicates`），搜索结果同样按内容哈希去重。

> **相关性分数语义**：检索默认是混合式的 —— 记忆引擎把向量相似度与经 sigmoid 归一化的 BM25 全文检索分支融合为单一的 [0,1] 分数；profile 页面通过单独的通道追加。带有关键词的查询（CVE ID、模型名、错误字符串）现在即便在向量空间中短小的“枢纽”记忆贴近每个查询时也能命中精确匹配。设置 `vector_store.lancedb_s3.hybrid: false` 可关闭全文检索分支；如果 FTS 索引不可用，服务也会自动降级为纯向量搜索。

### 4.2 知识库（import docs，RAG）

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

> 文档按内容寻址（`knowledge/{user}/{md5(content)}-{filename}`）：相同内容 + 相同文件名 = 幂等跳过；**任何内容变化 = 一个全新的文档**（所有分块重新导入；旧版本原样保留，绝不覆盖）。来自不同目录的同名文件不再互相覆盖。`knowledge get <source>` 返回该名称的最新版本。

### 4.3 会话备份与跨设备恢复（backup/restore）

> **跨设备恢复按 git 项目身份（projectID）匹配，而不是目录路径。**
>
> 同一个 git 仓库在任何设备上都会计算出相同的 projectID（来源：`git remote origin` →
> 根提交哈希）。Linux `/home/hehe/work/agentstore`、macOS `/Users/hehe/work/agentstore`
> 和 Windows `C:\Users\hehe\work\agentstore` 都能正确匹配 —— 真正的跨平台恢复。
>
> **消息计数保护**：恢复会比较本地与备份的消息数量 —— 本地更多则跳过（避免覆盖更新的数据），
> 备份更多则恢复。非 git 项目回退到按目录路径匹配。

```bash
# just set sync.enabled: true in config.yaml — the serve is auto-probed/bootstrapped
agentstore backup                          # back up sessions to S3 (all discovered projects with directory: auto)
agentstore restore ses_xxxx                # restore one session into the current project
agentstore restore --all                   # restore all sessions matching current projectID
zl run --session ses_xxxx "continue"       # zl sessions restore with `zl import`, opencode with `opencode import`
```

> 备份是**增量式**的：在你输入时，只有发生变化的消息会写成小的增量对象；完整的会话记录（`export.json` 检查点）会在会话静默约 2 分钟后重写一次（可调，见 §2.4）。恢复始终读取组装后的最新状态 —— 检查点和增量一视同仁。

> 没有完整保真备份的会话（源机器上从未运行过备份）会被标记为仅可召回并跳过，同时给出警告。`restore --all` 会报告 `Batch restore completed: imported X sessions` 以及逐条跳过信息 —— `Skipped Y locally newer sessions`、`Skipped Z sessions from other projects`，以及 `N sessions have no full-fidelity backup (recall-only)`。
>
> **恢复行为**：`restore --all` 会逐个会话地通过 `opencode import` 或 `zl import` 恢复（从备份 export.json 中的 `source_agent` 自动识别）。每个会话在其导入完成后会立即出现在 `opencode /sessions` 或 `zl /sessions` 中，因此你会看到会话计数逐步增长（这是预期现象）。恢复 60 个会话大约需要 1-2 分钟。

```bash
agentstore session show <id>              # full message timeline
agentstore session replay <id>            # episode timeline (falls back to messages when not consolidated)
agentstore session replay <id> -t 200     # truncate each message to 200 chars
```

> 消息输出通过前缀区分角色：`[user] >` 表示提示词，`[assistant]`（缩进）表示 LLM 回复，`[system] $` / `[tool] #`。`session list` 显示标题、created_at 和 updated_at（导入会话为源侧的真实时间），按更新时间从旧到新排序。**默认只列出原生 Agent 会话**（OpenCode/zl ID 形如 `ses_` + base62，内部无下划线；codex ID 是普通 UUID）。以下内容默认隐藏 —— `session list --all` 显示全部，并附带各分项的隐藏计数：
>
> - 旧式自动包装会话：`session-{ts}-{uuid8}`（来自裸 `mem add`）
> - 插件记忆采集会话：`ses_{unixts}_{hex6}`（由 opencode-mem0 插件的 `generateSessionId` 生成，并非原生 OpenCode ID）
> - 内部会话：`manual-adds-{date}-{device_id}` 每日聚合、`ses_agentstore_*` 重建会话等

```bash
agentstore session delete <id>            # delete a session and cascade (asks for confirmation)
agentstore session delete <id> --yes      # skip confirmation
```

> `session delete` 会不可逆地删除：从该会话提炼出的记忆（包括由它派生的 episode/task 以及引用它们的规则）、原始 `recall/` 采集对象和 `sessions/` 备份对象，以及它在同步/整合游标中的条目。

### 4.4 Episodes / Rules / Tasks（自动、零操作）

- **Episodes**：会话在空闲期被提炼为 goal/outcome/lesson；用 `agentstore consolidate status` 查看（实时阶段/进度/触发来源），用 `agentstore consolidate trigger` 异步触发（轮询进度直至完成；`--no-wait` 立即返回）。设 `consolidation.auto: false` 可关闭空闲循环（仅手动触发）
- **Rules**：跨 episode 的泛化经验和跨会话的工作模式指令，在下次会话自动注入（[Rule] / [Pitfall Rule] / [Troubleshooting Rule]）
- **任务续接**：被中断的工作会得到一张续接卡片；插件会提醒你“从上次中断处继续”
- **重试失败**：耗尽重试次数（默认 3）的会话会被搁置为永久失败，并被空闲循环跳过；`agentstore consolidate retry` 会重置所有被搁置的会话（或对选定会话反复执行 `-s <id>`），让空闲循环重新拾取；`--force` 还会立即触发一轮（与 `trigger` 一样异步 —— 轮询进度直至完成，`--no-wait` 立即返回）
- **状态整理**：规则重写会把旧的状态指纹退休为 `superseded`（保留以追溯血缘，不计入计数）；`agentstore consolidate gc` 会清理已被替换的条目以及向量记录已不存在的状态行（默认 dry-run，`--write` 才应用）。`consolidate status` 显示活动规则，并在存在垃圾时显示一行暗淡的 `+ N retired` 提示

### 4.5 产物（art）

```bash
agentstore art save ./report.pdf --desc "Q3 report" --tags "report,q3"
# ✅ Artifact saved: art-a1b2c3d4 (1.2MB)
#    file:///…/artifacts/default/cli/art-a1b2c3d4.pdf
agentstore art list --size 20 --page 1                  # 仅列元数据，支持分页
agentstore art update art-a1b2c3d4 --desc "Q3 final" --tags "report,final"
agentstore art get art-a1b2c3d4 -o /tmp/report.pdf   # downloads raw bytes via /content endpoint
agentstore art delete art-a1b2c3d4                    # explicit delete (does not cascade with session deletion)
```

### 4.6 REST API 与交互式文档

CLI 所做的一切在 `http://127.0.0.1:8080` 上同样是一个 REST 端点（无鉴权 —— 按设计仅限环回地址）。交互式 Swagger UI 位于 `http://127.0.0.1:8080/docs`（资源已本地打包，无 CDN 访问也可用）；原始 schema 位于 `/openapi.json`。带 curl 示例和注意事项的完整端点参考：[api.md](api.md)。从另一台机器访问时，转发端口：`ssh -L 8080:127.0.0.1:8080 <host>`。MCP 工具挂载在 `/mcp`。

### 4.7 插件（plugin）

`~/.agentstore/plugins/` 下的每个 Agent 插件目录都带有一个 `.agentstore-plugin.json` 清单（包名/版本、安装时间、安装来源、最低 AgentStore 服务版本、宿主 Agent 版本约束）—— 升级不再是盲目的 `rm + cp`，兼容性会针对实际运行的服务和宿主二进制进行检查：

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

- `install` 会复制插件，写入 `.agentstore-agent` 标记和清单（`source: bundled:<version>`）。发布包的 `install.sh` 已经完成了这一步；CLI 形式用于手动重装。由旧版本安装的插件会显示 `legacy (no manifest)` —— 重新运行新的 `install.sh` 为其打上标记。
- 服务兼容性 = 清单中的 `agentstore_min_version` 对比 `/health` 版本（低于即硬性阻断）；宿主兼容性 = Agent 的宿主约束对比 `<host> --version`（opencode `>=1.19.0 <2.0.0`；zl 针对其品牌版本为 `>=1.7.1` —— 底层 opencode 版本未暴露，也不追踪）。当服务不可达或无法确定版本时，检查会降级为 `unknown`/`skipped` —— 绝不会静默通过。
- `uninstall` 会以声明式方式还原每个 Agent 的集成（规范位于 `agentstore_cli/agent_specs/`），包括 zl 的 kmem 重新启用；它**不会**触碰记忆、会话或 `config.yaml`。

## 5. 服务管理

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

## 6. 升级与卸载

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

## 7. 部署拓扑

AgentStore 围绕**以 S3 后端作为唯一事实来源**构建。服务始终绑定 `127.0.0.1` —— 没有局域网客户端/服务端模式；记忆通过 bucket 共享，绝不通过服务端口共享。支持两种形态：

### 形态 1 —— S3 后端（生产环境，推荐）

每台机器都运行完整的套件（插件 + 服务），全部指向同一个 bucket：

```
laptop  ── plugin + service ──┐
                              ├──► one S3 bucket (memories / vectors / sessions / artifacts / usage)
desktop ── plugin + service ──┘
```

- 多写入者协调内置：设备范围的 state key、CAS 合并、用于规则整合的全局锁 —— 只需在每台机器上使用相同的 endpoint/bucket/凭证，别无所求；
- 跨设备续接开箱即用：每个服务的同步器备份各自的本地 OpenCode 会话，另一台机器上的 `agentstore restore` 将它们导入；
- 整合负载自动分担（哪台机器空闲就获取锁并运行该轮）；让各机器的版本大致对齐，并一起升级它们。

手边没有 bucket？用三条命令启动本地 MinIO（真正的 S3 后端，从试用到生产零切换成本）：

```bash
docker run -d --name minio -p 9000:9000 -p 9001:9001 -v minio-data:/data \
  -e MINIO_ROOT_USER=admin -e MINIO_ROOT_PASSWORD=<strong-password> \
  minio/minio server /data --console-address ":9001"
docker exec minio mc alias set local http://127.0.0.1:9000 admin <strong-password>
docker exec minio mc mb local/agentstore-demo
# then in ~/.agentstore/config.yaml storage.s3: endpoint_url http://127.0.0.1:9000,
# bucket agentstore-demo, access_key admin, secret_key <strong-password>
```

### 形态 2 —— 本地文件系统后端（仅试用）

无需 bucket，也无需 bucket 凭证 —— 完整的记忆流水线（refine → vectors → recall → consolidation）针对本地目录运行。用于评估和初次接触的试用。存储和向量切换到本地，但**提炼 LLM 仍需显式配置**：记忆提炼在每次写入时都会调用 LLM，因此 `llm.config` 必须指向真实可用的东西 —— 你的网关 / 一个 OpenAI 兼容 API，或你自己确实在运行的 Ollama（不要假设它必然存在）。在 `~/.agentstore/config.yaml` 中做协同改动：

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

使用 `backend: local` 时，`agentstore setup` 和 `agentstore service install` 会自动跳过 bucket 凭证门槛，因此 systemd 服务会立即启动。

⚠️ **在把你在乎的任何数据放入本地模式之前请先阅读** —— 所有数据都放在一台机器上的一个目录里。节点/磁盘故障意味着：

| 数据                                       | 节点/磁盘故障时                             |
| ------------------------------------------ | ------------------------------------------- |
| OpenCode 自身的会话（本地 `opencode.db`）  | ✅ 不受影响 —— 独立于 AgentStore 的存储后端 |
| 会话派生的记忆（facts / episodes / rules） | ⚠️ 丢失，但可通过重新导入再生成 —— 会有差异 |
| 知识导入                                   | ⚠️ 丢失，可从源文档再生成                   |
| 手动添加的记忆（`mem add`，无会话来源）    | ❌ 永久丢失                                 |
| 产物                                       | ❌ 永久丢失                                 |

还要注意：本地模式**没有跨设备能力**，也**没有从本地到 S3 的迁移路径** —— 之后切换到 S3 会从全新的记忆基底开始。一旦评估转为真实使用，就迁移到形态 1（上面的 MinIO 快速上手是摩擦最低的过渡桥）。

### 形态 3 —— 一个记忆池上运行多个编码 Agent（OpenCode + zl）

AgentStore 也服务于 **zl（Zhanlu CLI）**，它是 OpenCode v1.19.3 的一个衍生版本，作为第二个编码 Agent。两个 Agent 共享一个记忆池：记忆按用户键控（身份被扁平化），`app_id` 从项目（git remote/仓库名）解析 —— 因此在同一个项目中，zl 和 OpenCode 读写**相同的**记忆和会话，任何一个 Agent 都能恢复另一个开启的会话。每条记忆和会话都会记录是哪个 Agent 产生的（`metadata.source`，在 `agentstore session list` 中显示为 **Agent** 列），因此来源始终可观测，而无需对记忆池进行分区。

安装与插件布局：

```bash
agentstore setup --agent zl --write   # or --agent all for both
```

- zl 拥有**自己的插件副本**，位于 `~/.agentstore/plugins/zhanlu`（独立于 `plugins/opencode`，因此插件版本可以按 Agent 分化）；每个插件目录内的 `.agentstore-agent` 标记会为记忆的 `source` 字段盖章；
- 只把三个键合并进 `~/.config/zhanlu/zhanlu.json`（`plugin` / `mcp.agentstore` / `share:"disabled"`）；你已有的 `permission` 规则绝不会被触碰；
- 卸载会以与 OpenCode 相同的方式还原 zl 的合并。

**zl 的原生记忆（kmem）与交接契约。** zl 自带一套内置记忆子系统（kmem），会把会话提炼为 `~/.local/share/zhanlu/memory/<project>-<hash>/` 下的按项目 markdown。当 AgentStore 管理你的 zl 记忆时，两套系统会对每段对话双重提炼 —— 双倍的 LLM 成本、两个会分叉的记忆存储。因此 AgentStore 应用以下契约（pland #37 "Plan B"）：

- `agentstore setup --agent zl --write`（或 `agentstore kmem disable`）会在每个已知项目中**禁用 kmem**（在各个 `state.json` 中把 `enabled/autoInject/autoConsolidate → false`），此前会把原始值备份到 `~/.agentstore/kmem-disabled.json`；
- **你的原始 zl 会话绝不会被触碰** —— 它们和以前一样存放在 `zhanlu.db` 中；只有提炼层被暂停；
- `agentstore uninstall` 会**从备份恢复 kmem** —— 三个受管理的开关恢复到它们接入 AgentStore 之前的值（实时统计按设计继续演进；记忆目录已被删除的项目留给 zl 自己的重新搭建，这本来就是原生默认行为）。这是透明的移除，与 OpenCode 对称（OpenCode 的插件是纯增量式的，移除后会回到无记忆的默认状态）；
- 随时用 `agentstore kmem status` 查看；用 `agentstore kmem enable` 手动恢复。

执行 `setup --write` 后，**重启任何正在运行的 zl/OpenCode**，好让刚写入的 `.agentstore-agent` 标记生效（插件在加载时只读取一次）。

**两个 Agent 的备份/恢复。** `agentstore backup` 和 `agentstore restore` 对 opencode 和 zl 的工作方式完全相同。同步服务会轮询两个 Agent 的 serve（通过 config.yaml 中的 `sync.targets` 配置），恢复会从备份元数据中自动识别来源 Agent —— zl 会话用 `zl import` 导入，opencode 会话用 `opencode import` 导入。来自插件采集路径（实时记忆钩子）的会话也会和备份路径的会话一起出现在 `agentstore session list` 中。

⚠️ **新项目会重新激活 kmem**：zl 没有全局记忆开关（已在其二进制文件中核实），因此你第一次在**新**项目中使用 zl 时，它会在那里搭建一个全新的、已启用的 kmem 状态。重新运行 `agentstore kmem disable`（或 `agentstore setup --agent zl --write`）以覆盖它 —— 该操作是幂等的，并且只会备份**首次**看到的原始状态。

### 形态 4 —— 同一记忆池上的 codex CLI

**codex** 通过自己的 setup 路径加入同一个共享池（按用户键控的记忆、按项目解析的 `app_id`）—— `--agent all` 只涵盖 opencode+zl；codex 始终需要显式指定。与 opencode 路径类似，`--write` 也会安装开机自启服务（相同的凭证门槛语义），因此 codex 用户只需一条命令：

```bash
agentstore setup --agent codex --write --port auto  # codex integration + auto-start service
```

它写入的内容（全部可通过 `agentstore uninstall` 还原；原始文件备份在 `~/.agentstore/backups/` 下）：

- `~/.codex/config.toml`：一个 `[mcp_servers.agentstore]` 条目，指向 `http://127.0.0.1:<port>/mcp/` —— 端口跟随 `~/.agentstore/agentstore.port`，因此 MCP 和服务永不漂移（doctor 的 "MCP URL consistency" 检查会验证这一点）；
- codex 的**原生记忆被禁用**（`[memories] generate_memories=false, use_memories=false`）—— 与 zl 的 kmem 交接相同的防双重提炼契约（形态 3）；
- `~/.codex/AGENTS.md`：一段位于 `<!-- agentstore:begin -->` / `<!-- agentstore:end -->` 标记之间的受管理的记忆使用说明 —— 只有该块会被重写，标记之外你自己的指令不会被触碰；
- 一个 session_start 钩子（`~/.agentstore/codex-session-start-hook.sh`，并在 config.toml 中预计算了 `trusted_hash`），让新的 codex 会话能从记忆池中浮现相关记忆。

`agentstore doctor` 会校验整条 codex 链路（二进制、config.toml 解析、MCP URL 匹配、原生记忆关闭、sessions 目录、AGENTS.md 受管理区块、钩子脚本 + trusted hash）。如果只配置了 OpenCode，但 doctor 报出
`config.toml has 9529, actual service at 8081` 或 `session_start hook script: missing` 等 Codex 警告，请运行
`agentstore setup --agent codex --write --port auto`，对齐 MCP 端口并安装钩子。如果你不使用 Codex，这些警告不影响 OpenCode。

## 8. 向量后端与嵌入模型迁移

四个 `agentstore migrate` 子命令涵盖三种操作：**切换向量后端**（vectors 向量 + verify 校验）、**切换嵌入模型**（reembed 重新嵌入）以及**运维恢复**（clear 清除）。

### 源/目标能力矩阵

| 后端                 | 作为源 | 作为目标 | 目标选项                                                                                              |
| -------------------- | :----: | :------: | ----------------------------------------------------------------------------------------------------- |
| `lancedb_s3`         |   ✅   |    ✅    | `--s3-uri s3://bucket/prefix/`（endpoint/凭证默认取 `storage.s3`，可通过 `--endpoint/--region` 覆盖） |
| `mobilecloud`        |   ✅   |    ✅    | `--bucket <bucket-name>`（凭证通过 exports 中的 `VECTOR_ACCESS_KEY/VECTOR_SECRET_KEY`）               |
| `s3_vectors`         |   ❌   |    ✅    | 与 mobilecloud 相同（AWS 凭证通过 IAM 默认链，无需 exports）                                          |
| `aliyun_oss_vectors` |   ❌   |    ✅    | 与 mobilecloud 相同                                                                                   |

**源始终是 `config.yaml` 中配置的 provider** —— 迁移意味着“从你当前使用的后端迁出”，而不是任意的后端到后端转移。`s3_vectors` 和 `aliyun_oss_vectors` 没有完整枚举接口（mem0 的内置类缺少 `list_with_vectors`），因此它们是**仅可作为目标**的。

### 切换向量后端（vectors + verify）

```bash
# 1. Dry-run preview (writes nothing; bad target config, dimension mismatch, or an unreadable source fails at this stage)
agentstore migrate vectors --to mobilecloud --bucket my-vectors
# 2. Execute: target config check → identity hard-check → lock+grace → full copy → coarse verify → tombstone+audit → unlock
agentstore migrate vectors --to mobilecloud --bucket my-vectors --write
# 3. Independent read-only verify (repeatable; exit code 0=pass 1=fail)
agentstore migrate verify --to mobilecloud --bucket my-vectors --level full
# 4. Update the vector_store section of config.yaml as prompted and restart the service
```

- **迁移锁**：运行期间，所有记忆写入都会以 HTTP 409（"migration in progress"）被拒绝。锁带有 30 分钟 TTL，因此崩溃的进程不会永久锁死写入。
- **墓碑（Tombstone）**：完成后，来自旧配置的写入会以 409（"stale config"）被拒绝，从而防止对两个后端的双写。墓碑按**位置身份**匹配 —— 迁移到同一 provider 下的新 `s3_uri` 后，新位置可正常写入；只有旧位置被拒绝。
- **维度硬检查**：如果源向量维度与当前 embedder 不匹配，迁移会被直接拒绝（不兼容的语义空间需要重建，而非复制）。

### 切换嵌入模型（reembed）

在同维度模型切换之后（例如 gte-large → 多语言默认的 `intfloat/multilingual-e5-large`），用新模型**就地**重算每个向量 —— ids/payload/refs/created_at 都保留；每条记录都从其 payload 文本重新嵌入并按 id 覆盖。

```bash
# Full workflow: edit config → stop service → re-embed → start service
vi ~/.agentstore/config.yaml               # change embedder.config.model
agentstore stop                            # or systemctl --user stop agentstore
agentstore migrate reembed                 # dry-run preview (count / old→new model / dims)
agentstore migrate reembed --write         # execute the in-place re-embed
agentstore start                           # or systemctl --user start agentstore
```

- **必须先停止服务**：该命令在启动时探测存活状态，若服务正在运行则**直接拒绝**（退出码 1，包含 dry-run）—— 正在运行的服务仍持有旧 embedder，会在重新嵌入后继续写入旧模型的向量；就地更新也没有迁移锁保护，因此并发写入不安全。
- **仅限同维度**：如果新模型的维度与现有向量不同，命令会报错退出（lancedb 表 schema 是固定的）—— 维度变更意味着从头重建（重新导入/重新整合），而不是重新嵌入。
- **幂等**：当 `_meta.json` 已记录当前模型时会自动跳过；`--force` 仍会重跑（例如重建损坏的索引）；被中断的运行可以重跑（更新按 id 覆盖）。
- 身份元数据存放在 `_meta.json` 中（对于 `lancedb_s3`，它跟随 `s3_uri` 前缀；对于 vector-bucket 后端，它位于存储区的 `vectors/` 下），在新旧两种格式间兼容读写。
- 重新嵌入还要求当前后端具有完整枚举接口（`lancedb_s3`/`mobilecloud`）；首次使用某个模型需要联网下载其权重（fastembed 只下载一次；离线使用时请预先拷贝缓存 —— 见 FAQ）。

### 运维恢复（clear）

```bash
agentstore migrate clear --lock      # crash-leftover lock causing persistent 409s
agentstore migrate clear --tombstone # rolling back / rebuilding at the same location
```

⚠️ 在清除前请确保**没有正在进行的迁移** —— 删除一个活跃的锁会让两个迁移并发破坏目标；删除一个活跃的墓碑会让旧配置的客户端继续写入被弃用的后端。

## 9. 成本管理

AgentStore 代表你发起的每一次 LLM 调用都会按 **chat tokens**（prompt + completion）计账：

| 路径                      | 作用域       | 何时消耗 token                            |
| ------------------------- | ------------ | ----------------------------------------- |
| `mem add` / OpenCode 插件 | `mem0_infer` | 对每个采集到的消息批次进行记忆推断        |
| `import opencode`         | `mem0_infer` | 同样的推断，对历史会话回放                |
| 批量打标签                | `tags`       | 每个 add/import 批次一次调用（主题标签）  |
| 整合                      | `episodes`   | 每个会话记录（超长会话按分块）            |
| 整合                      | `rules`      | 每个符合条件的 episode 簇                 |
| 整合                      | `directives` | 每个符合条件的 auto-capture 簇            |
| 整合                      | `tasks`      | 每个被中断的会话检查点                    |
| 整合                      | `profiles`   | 每个实体 persona 页面（实验性，默认关闭） |

**嵌入调用不计入**（计价方式不同，不消耗 chat tokens）。用量按设备存储在 bucket 内的 `usage/state.json` 中（UTC 日期、保留 31 天、每 60 秒冲刷一次）—— 多设备总量会汇总。

```bash
agentstore usage              # today by scope + budget status
agentstore usage --days 14    # with daily history
curl localhost:8080/usage     # same as JSON (GET /usage)
```

### 每日预算

```yaml
# config.yaml — top-level section (do NOT put under llm:, which mem0 consumes wholesale)
budget:
  daily_token_limit: 2000000 # tokens/day, UTC; 0 = unlimited (default)
  llm_calls_per_minute_limit: 60 # 所有会话合计的滑动 60s LLM 调用上限；0 = 不限制
  llm_calls_per_session_per_minute_limit: 10 # 每个记忆会话的滑动 60s LLM 调用上限；0 = 不限制
```

当当日总量达到上限时，**新的 LLM 调用会被阻塞，直到 UTC 零点**，并按各路径优雅降级 —— 不会报错，也不会丢失数据：

- **整合**会跳过整轮（或在中途中止）；会话保持待处理状态，次日自动恢复 —— 不消耗重试预算。
- **`mem add` / 插件采集**会降级为**只存储原始会话**（响应中 `memories_created: 0`、`budget_exceeded: true`）；整合之后仍可对其进行提炼。
- **`import docs`** 会在文档中途停止；重新运行导入会从中断处继续（分块级幂等）。
- **批量打标签**会被静默跳过（现有的降级行为）。

预算是**软限制**：计数器每 60 秒冲刷一次，多设备的数据池异步合并，因此一阵突发可能会在闸门开启前略微超出。

每分钟调用上限使用进程内滑动 60 秒窗口（全局与按 `session_id`），在每次 LLM 调用前检查。被放行的调用即使随后上游失败也会占用一个名额；超限调用走与每日上限相同的 `BudgetExceeded` 优雅降级路径（不丢数据），窗口滑动后恢复可用。`agentstore usage` 会在 `LLM rate:` 行显示当前全局窗口用量。

### 每日 S3 预算

```yaml
budget:
  daily_s3_ops_limit: 30000 # 所有设备合计的 S3 操作数/天（UTC）；0 = 不限制
  daily_s3_bytes_limit: 3221225472 # 所有设备合计的 payload 字节数/天（3 GiB）；0 = 不限制
```

这是自动后台任务的账单保护，而不是交互式记忆的硬墙：

- **达到上限后暂停**：自动会话备份、自动整合。任务会在下一个 target/目录/会话（或轮次阶段）边界停止；正在处理的工作会完成，UTC 次日自动恢复。
- **始终允许**：`mem add`、插件采集、搜索/读取、artifact 上传下载，以及手动命令（`agentstore backup`、`agentstore consolidate trigger/retry/gc`）。手动命令会打印超限提示。
- 计数器来自同一份 `usage/state.json` 的 S3 指标，按所有设备汇总；`agentstore usage` 显示配额，`agentstore usage --s3` 查看分 scope 明细（`sync` 已从 `memory` 中单独归因）。
- 同样是软限制/近似值：计数器每 60 秒冲刷一次，字节数是 AgentStore 的 payload 字节，不是云厂商账单（不含请求开销）。

### 降低成本

- **按会话的推断检查点**（始终开启，`recall/{uid}/{sid}/.add_checkpoint.json`）。当前的调用方（插件 auto-capture、`mem add`、导入器）已经只发送各自的新消息，因此稳态 token 成本不变；该检查点的价值在于**幂等性**：一次重试写入如果其消息已经存储，会被完全跳过（不调用 LLM、不重复提炼），而逐字（`infer=false`）写入会推进检查点，因此 artifact 事件 / remember 流程的消息绝不会被同一会话后续的推断写入重新提炼。代价：每次调用多一次 S3 读/写（约 15-30ms）；检查点丢失会降级为旧版的“发送整批”行为（绝不丢数据）。
- `consolidation.batch_size`（默认 2）—— 每个空闲窗口提炼的会话数；主要的节流阀。
- `consolidation.idle_seconds`（默认 600）—— 需要静默多久才触发一轮。
- `consolidation.max_tokens`（默认 16384）—— 每次调用的 completion 上限；推理模型需要余量，普通对话模型可调低。
- `consolidation.rules.max_per_window`（默认 2）—— 每个窗口的规则泛化数。
- `import docs` 默认 `verbatim`（零 LLM）；只有 `--infer` 才付费做推断。
- 插件 auto-capture 会先把消息分批再推断 —— 更少、更大的调用，而不是每条消息一次。

## 10. FAQ

- **`embedder configured as fastembed but current installation does not include it`** —— pip 路径：`uv tool install 'agentstore[fastembed]'`（发布包的 `install.sh` 已包含它）；便携包：已内置；或将 `embedder.provider` 切换到你自己已有的 embedder 服务。
- **首次以 fastembed 启动时报 `Could not load model`** —— 运行 `agentstore embedder prefetch`（幂等，约 2.3 GB 下载到 `~/.cache/agentstore-fastembed`）。要使用自定义缓存，传入 `--cache-dir` 或设置 `env.FASTEMBED_CACHE_PATH`。huggingface.co 不可达？设置 `env.HF_ENDPOINT: https://hf-mirror.com`；该命令在需要时会回退到 ModelScope。完全离线？预先拷贝缓存，并用 `agentstore embedder prefetch --offline` 校验它。
- **ecloud `moma/kimi-k3.1-pro` 报 `HTTP 502: LLM extraction failed: Error code: 400`** —— 该网关拒绝任何显式的 `temperature` 或 `top_p`（即使值为 `1`）。请设置 `llm.config.is_reasoning_model: true`，让 mem0 不发送采样参数，然后执行 `systemctl --user restart agentstore`。
- **启动时报 `NoSuchBucket`** —— 先创建 bucket，或检查 `storage.s3.bucket` 和 `vector_store.lancedb_s3.s3_uri` 两处的拼写。
- **MCP 面板显示 `ECONNREFUSED`** —— MCP URL 端口漂移：`agentstore start` 会通过重写 opencode.json 自愈；或运行 `agentstore setup --write` 并重启 opencode。
- **切换嵌入模型 / 向量后端，或从中断的迁移中恢复** —— 参见 §7 “向量后端与嵌入模型迁移”。
- **新机器上记忆缺失** —— 三样东西必须一致：bucket AK/SK、`identity.user_id`、embedder 模型。
- **位于 SOCKS5 代理之后** —— 开箱即支持。
- **`status` 显示未运行，但实际在运行** —— 在 systemd 下这是预期现象：改用 `systemctl --user status agentstore`。
- **禁用会话备份** —— 在 config.yaml 中设 `sync.enabled: false`。
- **MinIO 报告磁盘空间不足 / 写入开始失败（502），但 bucket 看起来很小** —— 失败的 PUT 会在 `<minio-data>/.minio.sys/tmp` 中残留分片（在上游风暴后曾观察到 14-16 GB；删除 bucket 对象并不会释放它们）。用 `find <minio-data>/.minio.sys/tmp -type f -mmin +120 -delete` 清理（MinIO 约 24 小时后会自动 GC；故障期间可提前运行，并让写入方静默）。同时检查向量存储清单的增长：`lancedb_s3` 每 `optimize_every_commits`（默认 50）自优化一次。`agentstore storage cleanup` 默认仅做元数据预览，估算可回收的旧版本/未验证 S3 空间，不修改数据；停止服务及所有其他写入方后，`agentstore storage cleanup --force` 执行 LanceDB 原生 `optimize(cleanup_older_than=0, delete_unverified=True)`（仅在无并发读/写者时安全，旧版本不可回滚）。
- **记忆超过约 10000 条后 `mem list` 看起来被截断** —— 调高 config.yaml 中的 `memory.list_top_k`（默认 10000），或用 `mem list --size 50 --page N` 翻页。

## 11. 命令速查表

```bash
# service
agentstore start|stop|restart|status|logs|doctor|version
agentstore usage [--days N] [--s3]               # token/S3 usage & budgets (see §8)
agentstore service install|uninstall
agentstore embedder prefetch [--check|--offline] [--cache-dir PATH]
agentstore storage cleanup [--target vectors] [--force]              # 预估 / 执行 LanceDB 旧版本清理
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

更多：`agentstore <command> --help`。

## 附录 A：完整配置示例

将以下示例复制到 `~/.agentstore/config.yaml`，替换占位凭证，并按实际环境调整 endpoint、bucket
和模型。如果修改 bucket 名称，必须同时修改 `storage.s3.bucket` 和
`vector_store.lancedb_s3.s3_uri`。共享同一记忆池的所有设备必须保持相同的 `identity.user_id`。
所有支持的配置项及默认值见[配置参考](conf.md)。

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
    endpoint_url: https://eos-jinan-1.cmecloud.cn # <= 修改为你的 endpoint（使用资源池专属域名，不要用聚合域名）
    bucket: agentstore-work # <= 修改为你的 bucket 名称
    region: jinan1
    access_key: AAAAKKKKK
    secret_key: SSSKKKKK

artifacts:
  max_size_mb: 5120 # 单个 artifact 的 MiB 上限；5120 MiB = S3 单次 PUT 硬上限；超限写入会被拒绝

plugins:
  agentstore:
    capture_every: 10
    global_search: true
    default_scope: project
    compaction_min_interval_seconds: 1800
    auto_recall_min_interval_seconds: 60
    artifact_capture: true
    artifact_ignore_paths: []
    # opencode:       # 仅 OpenCode 宿主覆盖
    #   artifact_capture: false
    # zl:             # 仅 zl 宿主覆盖
    #   capture_every: 5

vector_store:
  provider: lancedb_s3
  lancedb_s3:
    s3_uri: s3://agentstore-work/vectors/

env:
  HF_HUB_OFFLINE: "0" # 离线/内网设为 "1"，并预先准备完整模型缓存
  HF_ENDPOINT: https://hf-mirror.com # 可选 HF 镜像；huggingface.co 不可达时可自动回退到 ModelScope
  MEM0_TELEMETRY: "false" # mem0 遥测默认关闭；设为 "true" 会向 PostHog 发送匿名使用与环境指纹事件

llm:
  provider: openai
  config:
    model: moma/kimi-k3.1-pro
    openai_base_url: https://ecloud.10086.cn/api/query/aigateway
    api_key: KKKKKKKKK
    is_reasoning_model: true # ecloud 的 kimi-k3.1-pro 拒绝任何 temperature/top_p（含 1），reasoning 模式让 mem0 不发送采样参数
    max_tokens: 8192

budget:
  daily_token_limit: 0 # 0 = 不限（默认）；例如 2000000 表示每日最多 2M tokens
  llm_calls_per_minute_limit: 60 # 所有 AgentStore 路径的滑动 60 秒 LLM 调用上限；0 = 不限
  llm_calls_per_session_per_minute_limit: 10 # 每个 memory session 的滑动 60 秒 LLM 调用上限；0 = 不限
  daily_s3_ops_limit: 30000 # 所有设备每日 S3 操作数（UTC）；0 = 不限
  daily_s3_bytes_limit: 3221225472 # 所有设备每日 S3 载荷字节数（3 GiB）；0 = 不限

redaction:
  enabled: false

embedder:
  provider: fastembed
  config:
    model: intfloat/multilingual-e5-large
```

使用此示例中的 `fastembed` embedder 时，请先运行 `agentstore embedder prefetch`，再执行 `setup`。
不要把真实凭证提交到源码控制。修改配置后，使用 `systemctl --user restart agentstore` 重启服务
（macOS 使用对应的 launchd 命令）。
