# Codex 支持（结论）

> 集成点与最终结论，通过阅读 codex 源码（codex-rs）确认。实现已完全落地。

## 0. 核心结论：codex 已有原生记忆系统

`codex-rs/memories/`（一个读 crate + 一个写 crate）加上 `core/src/context/memory.rs` 实现了一条与 agentstore 结构相似的记忆流水线：

| 组件     | codex 原生                                                                                    | agentstore 对应实现                   |
| -------- | --------------------------------------------------------------------------------------------- | ------------------------------------- |
| 阶段 1   | rollout 抽取（按会话 LLM -> raw_memory/summary -> state DB）                                  | `_consolidate_one`（会话 -> episode） |
| 阶段 2   | 全局 consolidation（合并到 `~/.codex/memories/` 文件产物 + consolidation 子代理）             | `_rules_pass`（episode -> rule）      |
| 读取路径 | 注入 developer 角色的 `memories.instructions` 片段（<=10k tokens，截断于 8.9KB）              | 插件首条消息记忆块                    |
| 存储     | state DB（SQLite）+ `~/.codex/memories/`（raw_memories.md、rollout_summaries/、git baseline） | S3 bucket + 向量存储                  |

**关键差异**：codex 原生记忆是**纯本地**的——无云同步、无跨设备、无对象存储、无向量语义检索（它按 usage_count/最近程度挑选 Top-N 文件，而非嵌入召回）。agentstore 的价值主张（云记忆底座 + 跨设备 + 语义检索）依然成立。

**结论**：与 kmem 一样的互斥情形——`setup --agent codex` 会禁用原生记忆（原始值备份在 manifest 中，由 uninstall 恢复）：

```toml
[memories]
generate_memories = false   # turn off the Phase 1+2 generation pipeline
use_memories = false        # turn off read-path injection
```

## 1. 集成架构：MCP + 导入 + hooks

```
+- W1 MCP tools (live Q&A) --------- ~/.codex/config.toml [mcp_servers.agentstore]
+- W2 rollout JSONL ingestion ------ ~/.codex/sessions/**/*.jsonl -> agentstore import codex
+- W3a hook injection (mechanism) -- [hooks.session_start] -> search_memory -> additionalContext
+- W3b hook capture (deterministic)  [hooks.stop/session_end/pre_compact] -> agentstore CLI writes
```

codex 有一套生命周期 hook 系统（`codex-rs/hooks/`，14 个事件）。`command` 类型处理器可以通过 stdout JSON `{"hookSpecificOutput":{"additionalContext":"..."}}` **注入模型上下文**——这是**机制保证**，与 opencode 插件的首条消息注入同类，而非 AGENTS.md 的模型遵从。将配置写入 `~/.codex/config.toml [hooks.*]` 即可；无需插件包。注意：配置必须嵌套在 `[hooks]` 表之下（顶层表会被严格的配置解析忽略）。

## 2. W1：MCP 工具（零改动）

```toml
# ~/.codex/config.toml
[mcp_servers.agentstore]
url = "http://127.0.0.1:8080/mcp"          # StreamableHttp transport
```

agentstore 的 `/mcp` 端点已经暴露 10 个工具，可直接使用。

## 3. W2：rollout JSONL 导入

存储格式 `~/.codex/sessions/rollout-<timestamp>-<uuid>.jsonl`，每行一个 `RolloutItem`：

| 变体                 | 内容                     | 导入处理                        |
| -------------------- | ------------------------ | ------------------------------- |
| `SessionMeta`        | 会话元数据行             | -> 会话信息（标题/目录/时间戳） |
| `ResponseItem`       | user/assistant 消息等    | -> messages[]                   |
| `TurnContext`        | 轮次上下文（cwd 变更等） | 导入时忽略；恢复时使用其 cwd    |
| 其他运行时元数据变体 | -                        | 跳过                            |

导入流水线：`agentstore/codex_importer.py` 中的 `_parse_rollout()` + `agentstore import codex`——复用 `POST /sessions/{sid}/messages`（`session_created_at`/`session_updated_at` 锚定真实时间），CHUNK=50 分批 + 状态文件续传；session_id 使用 rollout UUID；`metadata.source="codex"` 锚定 agent 归属。

## 4. W3：注入——hooks（机制）+ AGENTS.md（模型遵从）

- **session_start hook**：`~/.agentstore/codex-session-start-hook.sh`（从 stdin 读取 hook 输入 -> 以 cwd basename 作为查询 -> 搜索 top5 -> additionalContext；任何失败都以 0 静默退出，从而绝不打扰会话）。**信任模型绕过**：`trusted_hash = sha256(sort_keys compact JSON of the normalized handler)`；setup 直接写入 `[hooks.state."<config-path>:session_start:0:0"]`——无需 TUI 批准，无需绕过标志。
- **AGENTS.md 静态指令**：codex 支持 AGENTS.md（语义与 opencode 相同），但那属于模型遵从（建议性）——如实标注为辅助通道。
- **每轮注入（user_prompt_submit）实测每轮 +1.2s——不可接受**；v1 仅提供 session_start。每轮注入是未来工作，待缓存方案确定。

## 5. 关键缺口与修复结论（均已关闭）

| 缺口                                                             | 修复结论                                                                                                                                                                                                                                                                                                 |
| ---------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /sessions/{sid}/messages` 未透传 metadata                  | 已修复：端点接受 `metadata.source`；首次写入锚定它，None 不覆盖                                                                                                                                                                                                                                          |
| 导入路径未写入 `sync/cursor.json`（会话对 consolidation 不可见） | 已修复：导入后登记 cursor（最小侵入，与 sync 语义一致）                                                                                                                                                                                                                                                  |
| MCP 工具没有 `app_id` 项目作用域                                 | 已落地：MCP/REST 获得 `app_id`/`directory` 参数；服务端复刻插件解析逻辑（git remote owner-repo -> 仓库根目录名 -> 目录名）；写入路径通过 session_id 从 meta.json 反向解析目录锚点。已知缺口：历史记忆（含 episode/rule）没有 app_id 锚点，在严格作用域下不可见，因此 session_start hook 暂不传 directory |

## 6. 与原生记忆的互斥治理

- `setup --agent codex`：写入 `[mcp_servers.agentstore]` + `[memories]` 双重关闭（TOML 合并写入，而非覆盖；原始值备份在 manifest 中）；`uninstall` 逐字节恢复。
- TOML 编辑是外科式的（基于段落边界的文本操作），保留注释与格式而无需新依赖；setup 之后仅执行一次 `tomllib.loads` 解析后置检查（并非完整 schema 校验或 dry-run 通过）。

## 7. 跨 agent 恢复结论

**推荐："原生存储 + 读取侧归一化 + 恢复时转换"，而非统一存储格式。**

```
S3 (native fidelity)                 read-side normalization          restore conversion
opencode/zl: export.json          ->  unified message iterator         opencode: direct write
codex: rollout.jsonl as-is        ->  (parsers feed consolidation/     codex same-agent: byte copy
                                      the memory track)                cross-agent: export <-> rollout converter
```

理由：(1) 备份零转换、完全保真（无损恢复的前提）；(2) 归一化解析器是导入流水线的天然副产品，而非额外工作；(3) 转换器可独立测试——新增一个 agent 只需增加一个写入器 + 转换器，现有数据不受影响；(4) 当 agent 数量达到 4-5 个时再重新评估统一存储格式。

有损点（跨 agent 恢复只能做到 "可读 + 可继续"）：推理链、压缩状态表示、系统指令位置、子代理结构；工具调用映射（tool part <-> function_call/-output）是机械性的、低风险。

## 8. 非目标（结论）

- **跨 agent 恢复**（例如 opencode 会话 -> codex）不在范围内——那是格式构建，而非文件复制。同 agent 恢复 = 字节级文件复制（rollout 文件就是数据库，不依赖 state_db；跨设备 POC 已验证）；路径差异通过重写 session_meta 中的 cwd 处理。
- sync_service 轮询 codex 已经可行：会话是只追加的 JSONL 文件，因此文件系统目标可通过 mtime/offset 检测增量——比 API 轮询更简单。
- 每轮记忆自动注入与 compaction/artifact 捕获：hook 系统使它们在机制上可行；v1 不启用它们（延迟成本）。
