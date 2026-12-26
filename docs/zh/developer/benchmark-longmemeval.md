# LongMemEval 48q 基线

方法：`benchmark-testing.md`；测试框架：通过 `scripts/benchmark/shim_server.py`
mem0-OSS 适配器接入 `repos/memory-benchmarks`。原始产物：`results/longmemeval/`（已被 gitignore 忽略）。

## 被测配置

- 仓库 `.venv` 的 bench 实例，专用 bench 端口，生产对象存储上的隔离前缀 `benchmark/` +
  `benchmark-vectors/`
- Embedder `intfloat/multilingual-e5-large`（fastembed，本地）；LLM `kimi-k3`（reasoning，
  `max_tokens 8192`）用于抽取/回答/评判
- `--max-workers 5`；按问题隔离 `longmemeval_<qid>_<run_id>`；chunk 级检查点
  （`chunk_size=2`）；48 题分层子集，6 类型 × 8，seed 42

## 结果（摄入 12,006 对，零丢失）

| 检索截断 | 总体准确率 | 备注                 |
| -------- | ---------: | -------------------- |
| top-10   |      77.1% |                      |
| top-20   |      85.4% |                      |
| top-50   |  **89.6%** | 检索甜点区           |
| top-200  |      85.4% | 过宽的窗口会引入噪声 |

类别细分 @ top-50：single-session-assistant **100%** · single-session-preference **100%** ·
temporal-reasoning **100%** · single-session-user 87.5% · knowledge-update 87.5% ·
**multi-session 62.5% ← 最弱**（跨会话综合；与 LoCoMo 的 open-domain 缺口相呼应）。

数据完整性：48/48 题，`sum(total_pairs_failed)` = **0**（12,006/12,006）；空答案审计
@ top-10：0/48。一道受风暴损坏的题目在评分前被重置并重新摄入（将官方
top-50 从 91.7% 修正为诚实的 89.6%）。

## 覆盖范围（及未覆盖范围）

该 benchmark 端到端评测**写入路径 + 检索路径**：REST add → 按会话加锁的写入
流水线 → **一级提炼（会话消息 → 带指向原始会话 `refs` 的 mem0 抽取事实记忆）**
→ fastembed 本地嵌入 → `lancedb_s3` 持久化 → 四个截断点的混合搜索。
每个 QA 记忆池都由该流水线产生，因此这些分数直接度量了它。

**未覆盖：整合** —— 第二层“会话 → episodes/tasks/rules”的派生记忆层
从未被此框架实际执行，且该 benchmark 没有针对 episode/rule 质量的评分维度。
**关于 episode/rule 层的论断需要单独验证；它们并不能由这些
数字推出。** 同样超出范围：每日聚合会话路径、记忆生命周期操作、MCP 通道。

## 注意事项

- 48 题分层子集（小样本，95% 置信区间下约 ±13 pt），所有 LLM 角色均使用 `kimi-k3` —— 请视其为
  我们的内部回归基线；厂商公布的数字并非同类对比。
