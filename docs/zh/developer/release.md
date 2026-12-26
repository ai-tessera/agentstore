# AgentStore 发布与打包（维护者指南）

> 面向发布维护者。最终用户的安装与使用：`docs/zh/user/manual.md`。

## 分发渠道

| 渠道                   | 产物                                          | 受众                                                | 要求                 | 构建                       |
| ---------------------- | --------------------------------------------- | --------------------------------------------------- | -------------------- | -------------------------- |
| **便携运行时**（推荐） | `agentstore-<ver>-<platform>.tar.xz`（~250M） | 没有 Python 的最终用户                              | 无（插件依赖已打包） | `scripts/build_runtime.sh` |
| pip/wheel              | `agentstore-<ver>-py3-none-any.whl`           | 开发者；用 `agentstore[fastembed]` 做本地 ONNX 嵌入 | uv + PyPI 镜像       | `scripts/build_release.sh` |

平台：**linux-x86_64、darwin-arm64**——两者都在同一台 Linux 主机上构建（mac 通过 uv 对官方 wheel 的跨平台解析；`aarch64-apple-darwin` 使用 python-build-standalone 运行时）。

## 标准发布流程

```bash
# 0. Version consistency (pyproject baseline vs CHANGELOG / architecture.md / api.md×2;
#    code versions are importlib.metadata-driven, guarded against re-hardcoding)
./scripts/check_version.sh

# 1. Portable runtime packages (+ on-host verification)
./scripts/build_runtime.sh --verify

# 2. Wheel track (optional)
./scripts/build_release.sh --smoke

# 3. Tag → CI rebuilds (Linux executes tests; macOS is cross-assembled) and publishes
git tag -a v0.0.2 -m "release: v0.0.2" && git push --tags
```

选项：`--platforms linux-x86_64,darwin-arm64` · `--mirror <pypi mirror>`（默认 tuna；海外/CI 使用 `https://pypi.org/simple`）· `--pbs-base <URL>`（CPython 运行时下载源；默认官方 GitHub）· `--verify`（产物内 pytest + 隔离 HOME 的完整生命周期冒烟测试）。

运行时锁定：python-build-standalone `20261026`、CPython 3.11.18、经 sha256 校验、缓存在 `dist/.runtime-cache/`。升级方法：提升 `build_runtime.sh` 顶部的 `PBS_TAG`、`PBS_PY`、`PBS_BASE_DEFAULT` 以及两个 `PBS_SHA256` 哈希；清除缓存并用 `--verify` 重建。

## 包布局与安装语义

```
agentstore-<ver>-<platform>/
├── runtime/{python,lib}     # CPython + all deps (fastembed code included; model weights NOT included)
├── plugins/opencode/        # OpenCode plugin with bundled production node_modules
├── config/                  # config.yaml.example / exports.example
├── install.sh               # atomic runtime replace + CLI shim + config template (no overwrite)
├── LICENSE / NOTICE / THIRD_PARTY_LICENSES / README.md / VERSION
```

install.sh 安装到 `~/.agentstore/runtime`（原子替换；不保留回滚目录），shim 位于 `~/.local/bin/agentstore`；自动停止运行中的服务；打印版本变更；仅当新包缺少 fastembed 时才警告用户自行安装的 fastembed 被清除。

## 验证矩阵（发布闸门）

| 项目                   | 命令                        | 通过标准                                                      |
| ---------------------- | --------------------------- | ------------------------------------------------------------- |
| 产物内 pytest          | `build_runtime.sh --verify` | 完整套件与开发环境一致                                        |
| 隔离 HOME 生命周期冒烟 | 同上                        | install→start→import→search→stop→re-install→uninstall→cleanup |
| mac 组装检查           | 解包并检查                  | Mach-O arm64 python；零 ELF 泄漏；布局完整                    |
| E2E                    | `make e2e`                  | 12 项断言（服务/知识/sync/恢复往返）                          |
| 真实 bucket 读取回归   | 手动                        | 针对生产配置执行 mem list/search                              |

mac 备注：**没有 CI 作业在 macOS 上执行**（本组织没有 macOS ARM runner 权限）；`build-mac` 在 `ubuntu-latest` 上交叉组装，不做执行验证。macOS 无法本地模拟（QEMU 违反 EULA；没有 macOS 容器；darling 仅支持 x86_64）。Shell 层的 mac 兼容性由可移植的 `_timeout` 辅助函数和优先使用 `lsof` 的端口查找处理。

## 故障排查

| 症状                            | 原因                        | 修复                                                                            |
| ------------------------------- | --------------------------- | ------------------------------------------------------------------------------- |
| 构建卡在下载运行时              | 从中国访问 GitHub 缓慢      | `source ~/.proxy` 或 `--pbs-base <mirror>`；缓存可复用                          |
| sha256 不匹配                   | 缓存中下载不完整            | 删除 `dist/.runtime-cache/<file>` 后重试                                        |
| macOS "未验证的开发者"          | Gatekeeper 隔离             | `xattr -dr com.apple.quarantine ~/.agentstore/runtime`（install.sh 会自动尝试） |
| fastembed 模型下载失败          | 从中国无法访问 HF           | `env.HF_ENDPOINT: https://hf-mirror.com`，或预先填充 `~/.cache/fastembed`       |
| `agentstore: command not found` | `~/.local/bin` 不在 PATH 中 | `export PATH="$HOME/.local/bin:$PATH"`                                          |

## CI 发布流水线

`.github/workflows/release.yml`（标签 `v*`）：`build-linux`（ubuntu：构建+验证+上传）+ `build-mac`（**ubuntu 交叉组装**：构建+上传，不做执行验证）+ `build-wheel`（+冒烟）→ `release` 作业（SHA256SUMS + 最终版本一致性检查 + 带发布说明的 GitHub Release）。分支保护固化在 `scripts/setup_branch_protection.sh`（仅 squash + 必需闸门 + 禁止 force-push）。
