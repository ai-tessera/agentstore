# AgentStore

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

[English](README.md) | **简体中文**

**面向 AI Agent 的记忆即服务（Memory-as-a-Service）** —— 将记忆、会话与产物持久化到**你自己的对象存储桶**（MinIO / EOS / S3 兼容）。数据归你所有；换机器只需一条命令即可恢复。

- **六种记忆类型**：会话（完整保真）/ 记忆（手动 + 自动采集，LLM 提炼）/ 知识（文档 RAG）/ 情节 / 规则（自动泛化）/ 任务卡片（断点续跑）
- **零依赖安装**：便携运行时包（内置 CPython + fastembed 向量化 + LanceDB-on-S3 向量）支持 linux-x86_64 与 darwin-arm64
- **接入面**：OpenCode 插件（钩子驱动）+ MCP（任意 MCP 客户端）+ REST（Mem0 v3 兼容）
- **会话主权**：完整备份到你的桶，跨设备 `restore`，并提供仅文本的降级路径

## 快速开始

```bash
# Linux x86_64；macOS 请将 URL 和压缩包名中的平台改为 darwin-arm64
TAG=$(curl -fsSL --max-time 30 https://api.github.com/repos/ai-tessera/agentstore/releases/latest | grep '"tag_name"' | cut -d'"' -f4)
wget -c "https://github.com/ai-tessera/agentstore/releases/download/${TAG}/agentstore-${TAG#v}-linux-x86_64.tar.xz"
tar -xf agentstore-*-linux-x86_64.tar.xz && cd agentstore-*    # macOS: darwin-arm64
./install.sh                     # zero Python required (bundled runtime)
vi ~/.agentstore/config.yaml     # storage.s3: bucket endpoint/AK/SK; llm.config: gateway URL + key
agentstore embedder prefetch     # fastembed only; skips automatically when cached or using a custom embedder
agentstore setup --write --port auto  # wires the OpenCode plugin + installs the auto-start service
                                      # Codex 用户改用：agentstore setup --agent codex --write --port auto
                                      # 同时使用 OpenCode + Codex：两条 setup 命令都执行
agentstore doctor
```

继续之前，请替换 `~/.agentstore/config.yaml` 中的 S3 和 LLM 占位凭证。可以从
[完整配置示例](docs/zh/user/manual.md#附录-a完整配置示例)开始，并在[配置参考](docs/zh/user/conf.md)中查看全部配置项及默认值。

`agentstore embedder prefetch` 会把 fastembed 权重一次性下载（约 2.3 GB）到
`~/.cache/agentstore-fastembed`；当 `embedder.provider` 为 `ollama`、
`openai` 或其他外部嵌入服务时无需执行。此时该命令是空操作，`setup`
会继续正常启动服务。如果你已有 fastembed 缓存，把
`env.FASTEMBED_CACHE_PATH` 指向它（或传入 `--cache-dir`），命令会直接退出、不再下载。

使用 ecloud 的 `moma/kimi-k3.1-pro` 时，请设置 `llm.config.is_reasoning_model: true`：该网关拒绝任何显式的
`temperature`/`top_p` 参数，此设置可让 mem0 不发送采样参数。

没有服务管理器（例如容器环境）？用 `agentstore start && agentstore doctor` 代替 `setup --write`。

```bash
agentstore mem add "a fact worth remembering"   # write a memory
agentstore mem search "query" --top-k 5         # hybrid recall (vector + BM25 fused)
agentstore import docs ./docs --write           # knowledge import (RAG, idempotent)
agentstore backup && agentstore restore --all          # session backup & restore
```

## 核心命令

| 命令                                                      | 用途                                            |
| --------------------------------------------------------- | ----------------------------------------------- |
| `agentstore start\|stop\|restart\|status\|doctor`         | 服务管理与健康检查（`-v`/`--version` 打印版本） |
| `agentstore mem add\|search\|list\|get\|delete`           | 记忆操作                                        |
| `agentstore session list\|show\|replay\|delete`           | 会话时间线（消息/情节回放）与级联删除           |
| `agentstore import docs\|opencode\|zl\|codex`             | 知识 / 历史导入（`--all-projects` 自动发现）    |
| `agentstore knowledge list\|get`                          | 知识清单（`import docs` 的读侧）                |
| `agentstore backup` · `restore <id>\|--all`               | 会话备份与跨设备恢复                            |
| `agentstore art save\|get\|list\|delete`                  | 产物托管                                        |
| `agentstore consolidate status\|trigger\|retry`           | 情节/规则/任务提炼                              |
| `agentstore migrate vectors\|verify\|reembed`             | 向量后端迁移、校验与原位重新嵌入                |
| `agentstore storage cleanup [--target vectors] [--force]` | 预估/清理 LanceDB 旧版本与未验证 S3 文件        |
| `agentstore service install`                              | systemd/launchd 自启动（幂等；凭据校验后启动）  |
| `agentstore uninstall`                                    | 卸载（精确还原 OpenCode 配置；保留凭据）        |

## 支持矩阵

| Agent        | 版本约束          | 接入方式                                         |
| ------------ | ----------------- | ------------------------------------------------ |
| OpenCode     | `>=1.19.0 <2.0.0` | 插件（钩子：上下文注入 + 采集）+ 历史导入        |
| zl（Zhanlu） | `>=1.7.1`         | 配置合并 + kmem 交接 + 历史导入                  |
| Codex CLI    | 需要 hook 系统    | MCP 工具 + rollout 导入 + session_start 钩子     |
| 其他 Agent   | -                 | REST（`/v3`，Mem0 兼容）/ MCP（任意 MCP 客户端） |

| 操作系统 | 架构   | 安装方式                         | 自启动              |
| -------- | ------ | -------------------------------- | ------------------- |
| Linux    | x86_64 | 便携包（`.tar.xz`）或 pip >=3.11 | systemd 用户单元    |
| macOS    | arm64  | 便携包（`.tar.xz`）或 pip >=3.11 | launchd LaunchAgent |

Windows 不是打包安装目标；会话恢复路径跨平台可用
（`manual.md` 第 4.3 节）。

## 基准测试记分卡

可复现的内部基线（mem0 benchmark harness -> 通过 mem0-OSS shim 适配器接入 AgentStore；完整
方法与注意事项见链接记录）。该技术栈的检索宽度甜点为 **top-50**。

| 基准              | top-10 | top-20 | top-50    | top-200 | 备注                                                                                                                 |
| ----------------- | -----: | -----: | --------- | ------: | -------------------------------------------------------------------------------------------------------------------- |
| LoCoMo (1540q)    |  81.7% |  85.5% | 87.2%     |   89.1% | @top-20：single-hop 86.7 - multi-hop 86.2 - temporal 85.7 - **open-domain 72.9（最弱）**                             |
| LongMemEval (48q) |  77.1% |  85.4% | **89.6%** |   85.4% | @top-50：assistant/preference/temporal **100%** - user 87.5 - knowledge-update 87.5 - **multi-session 62.5（最弱）** |

- 记录：[LoCoMo 基线](docs/zh/developer/benchmark-locomo.md) - [LongMemEval 48q 基线](docs/zh/developer/benchmark-longmemeval.md)
- 覆盖范围：分数评估端到端写入 + 检索流水线（一级提炼：会话消息 -> 事实记忆）。整合层（会话 -> 情节/规则）**不**在这些基准的覆盖范围内——相关结论需要单独验证。
- 注意：这些是内部回归基线——模型/评判器/子集与厂商公布数字不同，并非同口径对比。LongMemEval 分支是 48 题分层子集（6 类 x 8，seed 42），48/48 全部导入、零丢失。

## 文档

| 文档                                                               | 内容                                    |
| ------------------------------------------------------------------ | --------------------------------------- |
| [用户手册](docs/zh/user/manual.md)                                 | 安装 / 部署拓扑 / 使用 / FAQ            |
| [REST API 参考](docs/zh/user/api.md)                               | 36 个端点、curl 示例、常见坑（`/docs`） |
| [架构](docs/zh/developer/architecture.md)                          | 系统设计（与代码一致，覆盖所有子系统）  |
| [LoCoMo 基线](docs/zh/developer/benchmark-locomo.md)               | 基线数字（top-10：81.7%）               |
| [LongMemEval 48q 基线](docs/zh/developer/benchmark-longmemeval.md) | 48 题分层子集（top-50：89.6%）          |
| [基准测试指南](docs/zh/developer/benchmark-testing.md)             | LoCoMo + LongMemEval 的可复现准备/运行  |
| [发布与打包](docs/zh/developer/release.md)                         | 维护者指南                              |
| [文档索引](docs/README.md)                                         | 英文 / 中文入口                         |
| [CONTRIBUTING.md](CONTRIBUTING.md)                                 | 两条规则 / 提交约定 / 文档纪律          |
| [CHANGELOG.md](CHANGELOG.md)                                       | 发布历史                                |

## 许可证

- **项目**：**Apache-2.0**
- **OpenCode 插件**：`plugins/opencode/` 派生自 mem0，仍为 **Apache-2.0**（保留原始 LICENSE）

参见 [NOTICE](NOTICE)。
