# 基准测试准备与复现指南

AgentStore 记忆基准测试（LoCoMo + LongMemEval）的标准搭建/运行指南。目标：任何人都能复现一次运行，并将其与已记录的基线进行比较。LoCoMo 基线记录位于 `benchmark-locomo.md`；本文件关注的是**让运行可重复**。

测试框架：`repos/memory-benchmarks`（外部克隆），通过 `scripts/benchmark/shim_server.py`（mem0-OSS API 适配器 + LLM 代理，用于剥离我们的推理模型网关拒绝的采样参数）驱动 AgentStore。所有基准测试数据都位于隔离的 bucket 前缀下（`benchmark/`、`benchmark-vectors/`）——绝不触碰生产数据。

## 0. 运行隔离（任何实验前必读）

**`user_id` 不能隔离基准测试对话。** 服务会把每个 `user_id` 归一化为规范身份（`identity.user_id`，默认 `default`；原始 id 仅保留在 `metadata.origin_user_id` 中）。隔离来自 `app_id`：shim 会把测试框架的每个 `user_id` 映射为 `app_id=locomo_{conv}_{run}`（以及 `longmemeval_{qid}_{run}`），导入/检索路径按该 `app_id` 过滤。将**同一个 run_id** 重新导入同一个 bucket 会混合新旧抽取结果，使 A/B 对比失效；新的 `run_id` 就是一个干净的命名空间。

协议（L0，零代码）：

- **每次实验运行都使用自己的 bucket 前缀 + 端口。** 创建 `.test/prefix-verify/config.yaml`（已被 gitignore；从 `agentstore_cli/templates/config.yaml` 开始），设置 `storage.s3.prefix` 和 `vector_store.lancedb_s3.s3_uri`（例如 `benchmark-exp2/`、`benchmark-vectors-exp2/`），启动一个专用实例（例如 9529），并让 `run_all.sh` 指向它：
  `BENCH_CONFIG=.test/prefix-exp2/config.yaml BENCH_PORT=9529 ./scripts/benchmark/run_all.sh exp2`
  （两者均可通过环境变量覆盖）。
- **Profile 层实验组**：`.test/` 下的专用配置模板——启用 consolidation 且 `auto: false`，仅打开 profiles（禁用 `episodes/rules/tasks`，`profiles.enabled: true`），`memory.include_profiles: true`。运行顺序与扁平实验组不同：完整导入 → `curl -X POST :PORT/consolidate/trigger`（生成 persona 页面）→ 然后运行测试框架。仅当某个实体的支撑记忆指纹发生变化时，页面才会重新生成。
- **按对话隔离**：在同一次运行内，每个对话都有自己的 `app_id` 命名空间；两个实验组面对完全相同的条件，因此 A/B 比较仍然有效。Persona profile 页面继承相同的 `app_id` 作用域。
- **绝不要向基线 bucket 重新导入。** 检查点按 run-id 且按 bucket 组织：针对 bucket X 写入的检查点绝不能复用于 bucket Y（有疑虑时删除过期的 `_ingestion_*.json`）。
- 对于 LoCoMo，persona 归属在按对话隔离下依然成立（双人对话在文本中带有姓名）。无姓名的 "User …" 事实仅对真正的 user↔assistant 来源有效（LongMemEval、真实 OpenCode 使用）。

## 1. 一次性准备

### 1.1 测试框架仓库与依赖

```bash
# external harness clone (mem0's benchmark suite; LoCoMo dataset is included in it)
git clone https://github.com/mem0ai/memory-benchmarks.git repos/memory-benchmarks

# harness deps go into the repo venv (tsinghua mirror works in mainland China)
.venv/bin/pip install aiohttp aiolimiter python-dotenv openai anthropic \
  -i https://pypi.tuna.tsinghua.edu.cn/simple
```

### 1.2 数据集

```bash
# LoCoMo (~1 MB) — shipped inside the harness clone; re-download only if missing
curl -L -o repos/memory-benchmarks/datasets/locomo/locomo10.json \
  https://raw.githubusercontent.com/snap-research/locomo/main/data/locomo10.json

# LongMemEval (500 questions) — or let the harness auto-download on first run
curl -L -o repos/memory-benchmarks/datasets/longmemeval/longmemeval_s_cleaned.json \
  https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/resolve/main/longmemeval_s_cleaned.json

# LongMemEval smoke dataset (6 truncated questions, deterministic seed 42)
.venv/bin/python3 scripts/benchmark/make_lme_smoke_dataset.py
```

网络说明：在中国大陆，没有代理可能无法访问 GitHub/HF——请在有 VPN 访问权限的机器上预先下载，或在主机上存在此类代理文件时先 `source ~/.proxy` 再执行 curl。

### 1.3 Bench 实例（隔离，端口 9528）

配置：`.test/prefix-verify/config.yaml`（已被 gitignore；从 `agentstore_cli/templates/config.yaml` 创建）。要点：

- **字面量存储凭证**——守护进程的凭证链优先使用 `~/.agentstore/exports` 而非 shell 环境变量；引用环境变量的配置在守护进程化时会取到错误的值。
- `storage.s3.prefix: benchmark/` 且 `vector_store.lancedb_s3.s3_uri` 隔离——与生产数据隔离（与 `scripts/benchmark/README.md` 使用同一对配置）。
- e5-large embedder（1024 维），refinement LLM `max_tokens: 8192`——与生产模板保持一致。
- `sync.enabled: false`，禁用 consolidation——基准测试运行不得进行 consolidation。
- 启动（run_all.sh 会自动执行此操作，复用健康的实例）：

```bash
HOME="${PWD}/.test/bench-home" AGENTSTORE_CONFIG="${PWD}/.test/prefix-verify/config.yaml" \
  agentstore start --config .test/prefix-verify/config.yaml --port 9528
```

### 1.4 LLM 网关

回答者/评判者调用流程：测试框架 → shim（`127.0.0.1:9600`）→ LLM 上游。默认模型 `kimi-k3`。通过 `LLM_UPSTREAM_BASE` / `LLM_UPSTREAM_KEY` / `ANSWERER_MODEL` / `JUDGE_MODEL` 环境变量覆盖上游/模型。之所以需要 shim，是因为推理模型网关会拒绝采样参数。

## 2. 一键运行

```bash
source ./exports

# LoCoMo: instance → ingest (parallel, checkpointed) → retrieval/answer/judge → diff vs baseline
nohup ./scripts/benchmark/run_all.sh <run_id> > results/locomo/<run_id>.log 2>&1 &
# smoke: ./scripts/benchmark/run_all.sh smoke2 --conversations 0 --limit-chunks 60 --max-questions 10

# LongMemEval: instance must be up; harness self-ingests (sequential per question!)
./scripts/benchmark/run_longmemeval.sh lme-smoke \
  --dataset-path "${PWD}/repos/memory-benchmarks/datasets/longmemeval/smoke6.json" --all-questions

# Compare any run against the baseline
.venv/bin/python3 scripts/benchmark/compare.py results/locomo/<run_id>            # summary only
.venv/bin/python3 scripts/benchmark/compare.py results/locomo/<run_id> results/locomo/p4s2  # delta vs baseline
```

环境变量覆盖：`BASELINE_RUN`（默认：已记录的基线运行）、`BENCH_PORT`（9528）、`CONCURRENCY`（16）、`SHIM_PORT`（9600）、`AGENTSTORE_BENCH_URL`。

**新的 `run_id` = 干净的记忆命名空间**（`app_id=locomo_<i>_<run_id>` / `longmemeval_<qid>_<run_id>`）——实验之间无需清空 bucket。

## 3. 检查点与恢复语义

三层，全部位于 `results/<benchmark>/<run_id>/` 下：

1. LoCoMo 导入检查点 `predicted_<run_id>/_ingestion_*.json`（对话级别，记录所用的 `user_id`）——重新运行会跳过已完成的单元。
2. 按问题的 JSON `predicted_<run_id>/conv*_q*.json`——检索 + 回答 + 评判结果；重新运行会跳过已存在的。
3. 统一的 `locomo_results_*.json`——最终导出（数十 MB，已被 gitignore；基线数字记录在 `benchmark-locomo.md` 中）。

断电后的恢复方式就是：重新运行同一条命令（已现场验证：运行中途断电，零损失）。

**在回答者提示词变更后重新回答一个子集**（无需重新导入）：

```bash
mkdir -p results/locomo/<exp>
cp -a results/locomo/<baseline>/predicted_<baseline> results/locomo/<exp>/predicted_<exp>   # cp -a: keep mtimes!
# delete the per-question JSONs of the subset you want re-answered, then:
./scripts/benchmark/run_all.sh <exp>
```

检查点携带原始的 `user_id`（例如 `locomo_0_<baseline>`），因此实验会读取基线的记忆命名空间——检索状态被复用，只有被删除的问题会重新运行 search+answer+judge。

## 4. LongMemEval 分阶段计划

规模：500 个问题，每个问题都有自己的会话 haystack——**共 246,750 轮（约为 LoCoMo 的 42 倍）**；测试框架按问题顺序导入，因此导入主导实际耗时。

| 阶段     | 范围                                                                                                   | 命令                                                                          | 预估                                   |
| -------- | ------------------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------- | -------------------------------------- |
| 3a smoke | 6 个问题（每类 1 个），每个截断为 3 个会话（约 189 轮）                                                | `run_longmemeval.sh lme-smoke --dataset-path .../smoke6.json --all-questions` | 约 1 小时                              |
| 3b 子集  | 48 个问题，分层 `--per-type 8`（种子 42）——**完成**（top-50 89.6%，记录见 `benchmark-longmemeval.md`） | `run_longmemeval.sh <run_id> --per-type 8 --max-workers 5`                    | 约 24k 轮，`--max-workers 5` 下约 3 天 |
| 3c 全量  | `--all-questions`（500）                                                                               | 推迟到 refinement 更快/批量化之后再运行                                       | —                                      |

**3b 并行化方法**（面向未来的子集运行）：将问题分片到 K 个测试框架进程——每个问题已经拥有自己的 user_id 命名空间，因此分片可以逐字复用配对级检查点；需要一个小的问题子集过滤补丁（测试框架仅提供 `--per-type` 分层选择）。**3c 排序：推迟**——将随 mem0 OSS 对比实验组和 README Benchmark Scorecard 作为最终性能评估批次一并回归。perf_bench.py 已降级：共享开发虚拟机的延迟数字既不可复现也无法辩护，且 LLM 网关主导端到端延迟；如评审者询问 S3 速度，可选做一次性的 "latency anatomy"（embed / vector-query / merge 分解，标注为指示性）。
