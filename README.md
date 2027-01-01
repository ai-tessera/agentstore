# AgentStore

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

**English** | [简体中文](README_zh.md)

**Memory-as-a-Service for AI agents** — memories, sessions, and artifacts persisted to **your own object storage bucket** (MinIO / EOS / S3-compatible). You own the data; switching machines is a one-command restore.

- **Six memory kinds**: sessions (full fidelity) / memories (manual + auto-captured, LLM-distilled) / knowledge (document RAG) / episodes / rules (auto-generalized) / task cards (resumption)
- **Zero-dependency install**: portable runtime package (bundled CPython + fastembed embeddings + LanceDB-on-S3 vectors) for linux-x86_64 and darwin-arm64
- **Surfaces**: OpenCode plugin (hook-driven) + MCP (any MCP client) + REST (Mem0 v3-compatible)
- **Session sovereignty**: full backups to your bucket, cross-device `restore` with a text-only degraded path

## Quick Start

```bash
# Linux x86_64; on macOS use darwin-arm64 in both the URL and archive name
TAG=$(curl -fsSL --max-time 30 https://api.github.com/repos/ai-tessera/agentstore/releases/latest | grep '"tag_name"' | cut -d'"' -f4)
wget -c "https://github.com/ai-tessera/agentstore/releases/download/${TAG}/agentstore-${TAG#v}-linux-x86_64.tar.xz"
tar -xf agentstore-*-linux-x86_64.tar.xz && cd agentstore-*    # macOS: darwin-arm64
./install.sh                     # zero Python required (bundled runtime)
vi ~/.agentstore/config.yaml     # storage.s3: bucket endpoint/AK/SK; llm.config: gateway URL + key
agentstore embedder prefetch     # fastembed only; skips automatically when cached or using a custom embedder
agentstore setup --write --port auto  # wires the OpenCode plugin + installs the auto-start service
                                      # codex users instead: agentstore setup --agent codex --write --port auto
                                      # OpenCode + Codex: run both setup commands
agentstore doctor
```

Before continuing, replace the placeholder S3 and LLM credentials in `~/.agentstore/config.yaml`.
Start from the [complete configuration example](docs/en/user/manual.md#appendix-a-complete-configuration-example)
and see the [configuration reference](docs/en/user/conf.md) for all supported options and defaults.

`agentstore embedder prefetch` downloads the fastembed weights once (about 2.3 GB) into
`~/.cache/agentstore-fastembed`; it is not required when `embedder.provider` is `ollama`,
`openai`, or another external embedding service. In that case the command is a no-op and `setup`
continues starting the service normally. If you already have a fastembed cache, point
`env.FASTEMBED_CACHE_PATH` at it (or pass `--cache-dir`) and the command exits without downloading.

For ecloud's `moma/kimi-k3.1-pro`, set `llm.config.is_reasoning_model: true`: the gateway rejects
any explicit `temperature`/`top_p`, and this setting prevents mem0 from sending sampling parameters.

No service manager (containers)? Use `agentstore start && agentstore doctor` instead of `setup --write`.

```bash
agentstore mem add "a fact worth remembering"   # write a memory
agentstore mem search "query" --top-k 5         # hybrid recall (vector + BM25 fused)
agentstore import docs ./docs --write           # knowledge import (RAG, idempotent)
agentstore backup && agentstore restore --all          # session backup & restore
```

## Core Commands

| Command                                                   | Purpose                                                           |
| --------------------------------------------------------- | ----------------------------------------------------------------- |
| `agentstore start\|stop\|restart\|status\|doctor`         | Service management & health checks (`-v`/`--version` prints ver)  |
| `agentstore mem add\|search\|list\|get\|delete`           | Memory operations                                                 |
| `agentstore session list\|show\|replay\|delete`           | Session timeline (message/episode replay) & cascade delete        |
| `agentstore import docs\|opencode\|zl\|codex`             | Knowledge / history import (`--all-projects` auto-discovery)      |
| `agentstore knowledge list\|get`                          | Knowledge inventory (read side of `import docs`)                  |
| `agentstore backup` · `restore <id>\|--all`               | Session backup & cross-device restore                             |
| `agentstore art save\|get\|list\|delete`                  | Artifact hosting                                                  |
| `agentstore consolidate status\|trigger\|retry`           | Episode/rule/task distillation                                    |
| `agentstore migrate vectors\|verify\|reembed`             | Vector-backend migration, verification & in-place re-embedding    |
| `agentstore storage cleanup [--target vectors] [--force]` | Preview/cleanup LanceDB old versions & unverified S3 files        |
| `agentstore service install`                              | systemd/launchd auto-start (idempotent; credential-gated start)   |
| `agentstore uninstall`                                    | Uninstall (precise reversal of OpenCode config; credentials kept) |

## Support Matrix

| Agent        | Version constraint   | Integration surface                                          |
| ------------ | -------------------- | ------------------------------------------------------------ |
| OpenCode     | `>=1.19.0 <2.0.0`    | Plugin (hooks: context injection + capture) + history import |
| zl (Zhanlu)  | `>=1.7.1`            | Config merge + kmem handover + history import                |
| Codex CLI    | hook system required | MCP tools + rollout import + session_start hook              |
| Other agents | -                    | REST (`/v3`, Mem0-compatible) / MCP (any MCP client)         |

| OS    | Arch   | Install                                    | Auto-start          |
| ----- | ------ | ------------------------------------------ | ------------------- |
| Linux | x86_64 | Portable package (`.tar.xz`) or pip >=3.11 | systemd user unit   |
| macOS | arm64  | Portable package (`.tar.xz`) or pip >=3.11 | launchd LaunchAgent |

Windows is not a packaged install target; session restore paths are cross-platform
(`manual.md` section 4.3).

## Benchmark Scorecard

Reproducible internal baselines (mem0 benchmark harness -> AgentStore via mem0-OSS shim adapter; full
methodology and caveats in the linked records). Retrieval width sweet spot for this stack: **top-50**.

| Benchmark         | top-10 | top-20 | top-50    | top-200 | Notes                                                                                                                  |
| ----------------- | -----: | -----: | --------- | ------: | ---------------------------------------------------------------------------------------------------------------------- |
| LoCoMo (1540q)    |  81.7% |  85.5% | 87.2%     |   89.1% | @top-20: single-hop 86.7 - multi-hop 86.2 - temporal 85.7 - **open-domain 72.9 (weakest)**                             |
| LongMemEval (48q) |  77.1% |  85.4% | **89.6%** |   85.4% | @top-50: assistant/preference/temporal **100%** - user 87.5 - knowledge-update 87.5 - **multi-session 62.5 (weakest)** |

- Records: [LoCoMo baseline](docs/en/developer/benchmark-locomo.md) - [LongMemEval 48q baseline](docs/en/developer/benchmark-longmemeval.md)
- Coverage: scores grade the end-to-end write + retrieval pipeline (level-1 distillation: session messages -> fact memories). The consolidation layer (sessions -> episodes/rules) is **not** covered by these benchmarks -- claims about it require separate validation.
- Caveat: internal regression baselines -- models/judges/subset differ from vendor-published numbers; not apples-to-apples. LongMemEval arm is a 48-question stratified subset (6 types x 8, seed 42), 48/48 ingested with zero loss.

## Documentation

| Document                                                               | Content                                         |
| ---------------------------------------------------------------------- | ----------------------------------------------- |
| [User manual](docs/en/user/manual.md)                                  | Install / deployment topologies / usage / FAQ   |
| [REST API reference](docs/en/user/api.md)                              | 36 endpoints, curl examples, pitfalls (`/docs`) |
| [Architecture](docs/en/developer/architecture.md)                      | System design (code-accurate, all subsystems)   |
| [LoCoMo baseline](docs/en/developer/benchmark-locomo.md)               | Baseline numbers (top-10: 81.7%)                |
| [LongMemEval 48q baseline](docs/en/developer/benchmark-longmemeval.md) | 48-question stratified subset (top-50: 89.6%)   |
| [Benchmark testing guide](docs/en/developer/benchmark-testing.md)      | Reproducible prep/run for LoCoMo + LongMemEval  |
| [Release & packaging](docs/en/developer/release.md)                    | Maintainer guide                                |
| [Docs index](docs/README.md)                                           | English / Chinese entry point                   |
| [CONTRIBUTING.md](CONTRIBUTING.md)                                     | Two Rules / commit convention / docs discipline |
| [CHANGELOG.md](CHANGELOG.md)                                           | Release history                                 |

## License

- **Project**: **Apache-2.0**
- **OpenCode plugin**: `plugins/opencode/` is forked from mem0 and remains **Apache-2.0** (original LICENSE preserved)

See [NOTICE](NOTICE).
