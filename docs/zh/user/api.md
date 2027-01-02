# AgentStore REST API 参考

> Version 0.0.3。推荐使用 **交互式 Swagger UI**：`http://127.0.0.1:8080/docs`
> （静态资源已随包内置 —— 无需 CDN/互联网即可使用）；
> 原始 schema 位于 `/openapi.json`（可导入 Apifox/Postman）。

## 1. 基础信息

| 项目           | 值                                                                         |
| -------------- | -------------------------------------------------------------------------- |
| Base URL       | `http://127.0.0.1:8080`（默认端口；`agentstore status` 会显示实际端口）    |
| 鉴权           | 无 —— 设计上仅限回环访问。未加网关时切勿将端口暴露到局域网                 |
| 远程浏览器访问 | `ssh -L 8080:127.0.0.1:8080 <host>`（VS Code Remote 会自动转发）           |
| 写入           | **同步** —— add/import 返回 `200` 即表示数据已持久化                       |
| 健康检查       | `GET /health` → `{"status":"ok","service":"agentstore","version":"0.0.3"}` |
| mem0 SDK 探测  | `GET /v1/ping/` → `{"status":"ok", ...}`                                   |
| MCP            | Streamable HTTP 挂载于 `/mcp`（10 个工具，见 §6）                          |

## 2. 错误模型

所有错误均为 JSON `{"detail": "..."}` —— 绝不返回裸 500 HTML 页面。

| 状态码 | 含义                                                      |
| ------ | --------------------------------------------------------- |
| 400    | 错误请求（非法参数、无法解码的 base64、格式错误的过滤器） |
| 404    | 资源未找到（记忆 / 产物 / 知识文档）                      |
| 409    | 迁移门禁拒绝写入（锁或 tombstone 处于活动状态）           |
| 422    | 缺少或非法的必填 body 或查询字段（FastAPI 校验）          |
| 500    | 未映射到更具体状态码的内部存储/向量故障                   |
| 502    | infer 写入时上游 LLM 网关失败                             |
| 503    | 同步或整合服务未运行（配置中被禁用）                      |

会话读取/删除是幂等的：未知会话返回 `200` 并带空的消息/episode 列表
（或计数为零的删除结果），而不是 `404`。

## 3. 端点地图

**Mem0 平台兼容（v3/v1）：记忆、实体、事件**

| 方法与路径                       | 用途                                                                                    |
| -------------------------------- | --------------------------------------------------------------------------------------- |
| `POST /v3/memories/add/`         | 写入对话消息并提炼记忆（见 §4.1）                                                       |
| `POST /v3/memories/search/`      | 混合语义搜索（见 §4.2）                                                                 |
| `POST /v3/memories/`             | 列出记忆 —— **用 POST，不是 GET**（mem0 的怪癖；`page`/`page_size` 可选）               |
| `GET /v1/memories/{id}/`         | 获取单条记忆                                                                            |
| `PUT /v1/memories/{id}/`         | 更新文本/元数据（`{"text": ...}` 或 `{"data": ...}`）                                   |
| `DELETE /v1/memories/{id}/`      | 删除单条记忆                                                                            |
| `DELETE /v1/memories/?user_id=`  | 删除某用户的全部记忆；`app_id`/`run_id`/`agent_id` 可缩小范围（见 §4.5）                |
| `GET /v1/memories/{id}/history/` | 记忆的变更历史                                                                          |
| `GET /v1/event/{event_id}/`      | 异步事件占位 —— 始终返回 `{"status":"completed"}`（写入是同步的）                       |
| `GET /v1/entities/`              | Mem0 `AllUsers` 信封：`count` + `{type,name,totalMemories}` 行；`page`/`page_size` 可选 |

**会话（AgentStore 扩展）**

| 方法与路径                              | 用途                                    |
| --------------------------------------- | --------------------------------------- |
| `POST /sessions/{sid}/messages`         | 保存原始会话消息（导入器路径；见 §4.3） |
| `GET /sessions/{sid}?user_id=`          | 完整消息时间线                          |
| `GET /sessions/{sid}/episodes?user_id=` | 从会话中提炼出的 episode（回放数据源）  |
| `GET /sessions?user_id=`                | 列出会话                                |
| `DELETE /sessions/{sid}?user_id=`       | 删除会话并级联（记忆/对象/游标）        |

**产物 / 知识 / 备份 / 治理**

| 方法与路径                                                 | 用途                                                                                                                                                    |
| ---------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `POST /artifacts`                                          | 保存产物（`content` 文本 **或** `content_base64` 二进制；可选 `filename`/`description`/`tags`；用于 LLM/MCP 工具兼容）                                  |
| `POST /artifacts/upload`                                   | Multipart 上传（原始字节 → S3，无 base64 膨胀；`file` + `session_id` 必填；保存原始文件名；可选 `tags`）                                                |
| `GET /artifacts/{id}`                                      | 获取产物元数据 + 内容（O(1) 索引指针解析）                                                                                                              |
| `PATCH /artifacts/{id}`                                    | 仅更新元数据（`filename`/`description`/`tags`；未传字段不变；内容不可修改）                                                                             |
| `GET /artifacts/{id}/content`                              | 获取原始字节（Content-Type 由扩展名决定；返回 text/* image/* application/* 等）                                                                         |
| `DELETE /artifacts/{id}`                                   | 删除产物 + _index 指针（显式操作；不会从 delete_session 级联）                                                                                          |
| `GET /artifacts?user_id=[&session_id=][&page=&page_size=]` | 仅列出产物元数据；传 `page_size` 启用分页（`page` 默认 1）                                                                                              |
| `POST /knowledge/docs`                                     | 导入知识文档（见 §4.4）                                                                                                                                 |
| `GET /knowledge/docs?user_id=`                             | 列出已导入文档                                                                                                                                          |
| `GET /knowledge/docs/content?source=&user_id=`             | 获取文档原文（pdf → 提取出的文本）                                                                                                                      |
| `POST /backups`                                            | 触发一轮备份轮询（`agentstore backup` 会调用此端点）                                                                                                    |
| `GET /backups`                                             | 列出已备份到 S3 的会话                                                                                                                                  |
| `GET /backups/{sid}`                                       | 下载会话 `export.json`（兼容 opencode-import；包含 `project_id`）                                                                                       |
| `POST /sessions/restore`                                   | 恢复会话（projectID 匹配 + 路径重映射 + 消息数保护）                                                                                                    |
| `POST /consolidate/trigger`                                | 异步触发一轮整合（立即返回 `started`；运行中重复触发返回 `started=false` + 当前进度）                                                                   |
| `GET /consolidate/status`                                  | 待处理/已整合/失败计数、下次运行预估、实时轮次进度（`running`）、最近触发来源（`last_trigger`）                                                         |
| `POST /consolidate/retry`                                  | 重置永久失败的会话以便重新拾取（body：`session_ids` 可选列表，`immediate` 会同时异步触发一轮 —— 响应 `triggered`；轮询 `/consolidate/status` 查看进度） |
| `POST /consolidate/gc`                                     | 垃圾回收状态僵尸条目（被取代的规则 / 悬空的 `rule_id` 404 / 孤儿任务卡）；body：`dry_run`（默认 `true` —— 仅报告，传 `false` 才持久化）                 |
| `GET /tasks/active[?scene=<project-path>]`                 | 进行中的任务卡（插件按 cwd 注入）                                                                                                                       |
| `GET /usage[?days=7]`                                      | Token 用量与预算状态（F14）：按 scope 统计今日的 prompt/completion/total、`limit` + `exceeded`、每日历史（UTC，所有设备汇总）                           |

## 4. 核心端点详解

### 4.1 `POST /v3/memories/add/` —— 写入 + 提炼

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

→ `200`：`{"results": [...], "memories_created": N, "duplicates_removed": M, "session_id": "...", "session_path": "..."}`

```bash
curl -s http://127.0.0.1:8080/v3/memories/add/ -H 'Content-Type: application/json' -d '{
  "messages": [{"role":"user","content":"生产桶是 example-bucket"}],
  "user_id": "hehe", "infer": false, "tags": ["运维"]
}'
```

### 4.2 `POST /v3/memories/search/` —— 混合检索

```json
{ "query": "生产桶在哪", "user_id": "hehe", "top_k": 10, "filters": { "AND": [{ "tags": "运维" }] } }
```

→ `{"results": [{"id","memory","score","metadata",...}], "total": N}`。
`score` 是 **[0,1] 区间内的 mem0 混合分**（语义分 + sigmoid 归一化的 BM25）——
并非原始余弦相似度；见坑点 ⑤。

### 4.3 `POST /sessions/{sid}/messages` —— 原始会话保存

```json
{
  "user_id": "hehe",
  "messages": [...],
  "infer": false,
  "session_created_at": 1762000000,   // optional: source-side real times, so
  "session_updated_at": 1762100000    // import time is not recorded as session time
}
```

### 4.4 `POST /knowledge/docs` —— RAG 文档导入

```json
{ "source": "guide.md", "user_id": "hehe", "content": "...", "infer": false, "tags": ["agent"], "dry_run": false }
```

需要且仅需要 `content`（md/txt）**或** `content_base64`（pdf）之一。
按内容哈希幂等：重复运行会跳过未变化的 chunk；**任何内容变化 = 一个全新的
文档版本**（旧版本保留）。

### 4.5 `DELETE /v1/memories/` —— 按范围批量删除

`user_id` 必填。不带其他参数时是用户级全量清空（兼容 mem0 `deleteAll`）。
`app_id`、`run_id`、`agent_id` 可选，多个条件按 AND 组合：删除项目不会影响
全局记忆和其他项目，删除会话使用 `app_id` + `run_id`。`run_id` 也会匹配
`metadata.session_id`，因此早期未写入 run ID 的自动捕获会话行也能被删除。
缺少所请求键的行不会命中。

```bash
curl -X DELETE 'http://127.0.0.1:8080/v1/memories/?user_id=hehe&app_id=my-repo'
curl -X DELETE 'http://127.0.0.1:8080/v1/memories/?user_id=hehe&app_id=my-repo&run_id=ses_123'
```

## 5. 坑点

1. **对 mem0 SDK 调用方，`session_id` 位于 `metadata` 内** —— mem0 SDK 没有
   顶层 `session_id`，因此插件把它放进 `metadata`。当顶层字段缺失时，服务端
   会回退到 `metadata.session_id`。能发顶层字段时就发顶层字段。
2. **`timestamp` 为相对日期提供锚点** —— 消息中的“昨天/上周”是相对
   `timestamp` 解释的，而非墙钟时间。回放历史会话或运行 benchmark 时必填。
3. **列表用 `POST /v3/memories/`，而非 GET**（mem0 v3 兼容）。
4. **分页**：不带 `page`/`page_size` 的 `POST /v3/memories/` 返回
   全部内容（上限 `memory.list_top_k`，默认 10000）；两个参数都传则返回分页
   响应 `{"count","page","page_size","results"}`。这两个参数既可从 JSON body
   接受，**也**可来自 URL 查询参数（`?page=1&page_size=20`，这正是
   mem0ai JS SDK 和 mem0 Python 客户端发送它们的方式；两者同时存在时查询参数
   优先）。当后端支持时（lancedb_s3），分页响应在存储侧提供，并返回
   **存储原生顺序**（不按 `created_at` 排序）；非分页路径保留旧的升序排序。
5. **搜索分数是 mem0 混合分** —— mem0 将语义分与 sigmoid 归一化的 BM25
   关键词分支融合；profile 页在独立通道中追加，不与事实竞争。分数不是原始
   余弦。0.44 的命中可能就是正确答案；比较相对顺序，而非绝对
   阈值。可通过 `vector_store.lancedb_s3.hybrid: false` 禁用关键词分支。
6. **`GET /v1/event/{id}/` 是占位桩**，始终返回 `completed` —— 写入
   是同步的，没有异步事件队列。
7. **`user_id` 处处必填** —— 对搜索/列表而言它可来自
   顶层 **或** `filters`（含 `AND`/`OR` 嵌套）；两者之一
   必须存在，否则返回 400。

8. **无会话写入会归入每日会话** —— 不带
   `session_id` 的 add 会落入 `manual-adds-{YYYYMMDD}-{device_id}`（每台机器每天
   一个聚合会话），而不是每次调用一个全新的单消息会话。旧的
   `session-{ts}-{uuid8}` 自动会话会被 `session list` 隐藏，除非
   传入 `--all`。整合永远不会拾取这两类会话（其候选集
   仅来自同步游标）。

## 6. MCP 工具（`/mcp`）

面向任意 MCP 客户端（Claude Code 等）的通用接口。当前暴露 **10 个工具**（并非完整的 REST 镜像）。

### 工具列表

| 工具                                                | 用途                                   |
| --------------------------------------------------- | -------------------------------------- |
| `add_memory`                                        | 保存消息并提炼为记忆                   |
| `search_memory`                                     | 对长期记忆做语义搜索                   |
| `get_memory` / `delete_memory` / `get_all_memories` | 单条读取 / 删除 / 列出                 |
| `save_artifact`                                     | 将产物（代码/文档/图片）保存到对象存储 |
| `get_artifact`                                      | 按 ID 获取产物内容（文本/二进制）      |
| `list_artifacts`                                    | 列出某用户或会话的全部产物             |
| `get_session_history`                               | 某会话的完整消息历史                   |
| `get_knowledge_doc`                                 | 按来源名获取已导入的知识文档           |

### 取舍理由

MCP 接口是智能体**在对话中按需调用**的那组工具。每个工具的 schema 会占用约 100–300
token 的常驻 LLM 上下文。工具按以下原则挑选：

1. **最小完备接口**：只保留与智能体相关的操作，不含运维/维护类端点。备份、恢复、整合、迁移和健康检查仅保留在 CLI/REST。
2. **推送-拉取互补**：插件已注入的信息（记忆计数、规则、任务卡）无需拉取工具。例如 `tasks/active` 在首条消息时被推送注入。
3. **对称闭环**：每个资源域都必须闭合其写后读路径。产物有 `save` → `get + list`（读路径）；知识有导入 → `get_knowledge_doc`（获取原文）。
4. **可被搜索替代的端点省略**：`list_sessions` 和 `get_session_episodes` 的内容会被整合提炼为可搜索记忆 —— `search_memory` 即可回答“我们上次做了什么”，无需专门的列表工具。
5. **不含危险操作**：不可逆操作（清空全部记忆、级联删除会话）绝不出现在 MCP 工具中。

### 未暴露的端点

| 未暴露的端点            | 原因                                   |
| ----------------------- | -------------------------------------- |
| `PUT /v1/memories/{id}` | delete+add 等价                        |
| `DELETE /v1/memories/`  | 批量/清空 —— 对智能体接口过于危险      |
| `/sessions` 列表/删除   | 级联删除不可逆；跨会话知识已由搜索覆盖 |
| `/consolidate/*`        | 运维触发/监控，仅限 CLI                |
| `/backups/* /restore`   | 备份/恢复属于管理操作                  |
| `/tasks/active`         | 插件在首条消息时注入任务卡（推送）     |
| `/health /docs /ping`   | 基础设施端点                           |

> `/redoc` 已禁用（其静态资源仅来自 CDN）。请使用 `/docs`。
