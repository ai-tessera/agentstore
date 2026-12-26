# LoCoMo 基线

方法：`benchmark-testing.md`（标准化的准备/运行指南；一键 `./scripts/benchmark/run_all.sh <run_id>`，
幂等续跑；当基线运行产物存在时自动比对）。测试框架：通过
`scripts/benchmark/shim_server.py` mem0-OSS 适配器接入 `repos/memory-benchmarks`。原始产物：`results/locomo/`（已被 gitignore 忽略）。

## 被测配置（对齐生产配置）

- AgentStore，使用隔离的桶前缀（生产对象存储上的 `benchmark/` + `benchmark-vectors/`），
  同步/整合关闭，使用专用 bench 端口
- Embedder `intfloat/multilingual-e5-large`（fastembed，本地）；LLM `kimi-k3`（reasoning，
  `max_tokens 8192`）作为 refiner/answerer/judge
- 摄入：5882 轮对话，mem0 风格的推理写入，16 路并发，5.4 小时实际耗时，丢失 42 个 chunk
  （0.7%，网关 429 重试耗尽），add 的 p50 为 45 秒
- 回答+评判：1540 个问题，约 13 小时实际耗时

## 结果（1540 个问题，LoCoMo 类别 1–4；类别 5 对抗性问题按测试框架默认排除）

| 检索截断 | 总体准确率 | 备注                       |
| -------- | ---------: | -------------------------- |
| top-10   |  **81.7%** | 最接近生产的召回窗口       |
| top-20   |  **85.5%** | 下方为类别细分             |
| top-50   |      87.2% |                            |
| top-200  |      89.1% | 上限校验（召回不再是瓶颈） |

类别细分 @ top-20：single-hop 86.7%（n=841）· multi-hop 86.2%（n=282）· temporal 85.7%
（n=321）· **open-domain 72.9%（n=96）← 最弱**（对话从未陈述的世界知识）。

另已验证：真实条件下的续跑 —— 运行中途整机断电，次日续跑跳过了
摄入以及所有已回答的问题，零丢失。

## 后续实验（针对此基线预先注册的 A/B）

| 被测改动                                    | @top-20 结果                               | 结论                                                                                                       |
| ------------------------------------------- | ------------------------------------------ | ---------------------------------------------------------------------------------------------------------- |
| answerer 提示词补丁（4 条规则），记忆不变   | open-domain 71.9%（−1.0pt）                | 负向 —— 瓶颈在记忆侧，而非 answerer                                                                        |
| 软信号提炼提示词，全量重新摄入（+30% 池）   | open-domain 68.8%（−4.2pt），总体 −1.8     | 负向 —— 检索稀释盖过了信号增益；提示词已回退                                                               |
| 通过独立检索通道注入按实体生成的 profile 页 | open-domain 72.92%（Δ 0.00pt），总体 +0.26 | 负向 —— 通道本身合理（无稀释），但内容毫无推动；该层保持默认关闭（`consolidation.profiles.enabled=false`） |

结论链：open-domain 是记忆侧的缺口；同池特征注入会稀释检索；一个
独立的 profile 通道在机制上是合理的，但生成的 profile 内容无法带来实质提升
（**已结题** —— 若要重启需重新预先注册）。

## 注意事项

- 可比性：厂商公布的 LoCoMo 数字（例如 mem0 约 67% J）使用了不同的 answerer/judge
  模型与提示词 —— 并非同类对比。请将 81.7–89.1% 视为我们的内部回归基线：
  未来的检索/记忆改动应重跑此流程并与之对比。
- 成本边界：benchmark 的 answer/judge LLM 调用经 shim→网关直连，**不会**出现在
  `agentstore usage` 中（只追踪 AgentStore 内部的 LLM 调用）。
- 0.7% 的摄入丢失没有续跑重试路径（会话检查点会标记完成）—— 对
  基线来说可接受；若确需 100%，可加上 `ingest --retry-failed`。

LongMemEval 基线：`benchmark-longmemeval.md`（48q 分层，top-50 89.6%）。
