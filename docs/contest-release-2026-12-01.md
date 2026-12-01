# LevelProof · 2026-12-01 release

### 参赛作品

- 无痕浏览器实跑公开创空间的图 1 双意图与图 2 单向门，3/3 个案例得到 PASS。公开预设离线运行。[魔搭创空间](https://modelscope.cn/studios/yingchu/levelproof) · [GitHub（MIT）](https://github.com/ZhangJ83/levelproof) · [B 站公开演示](https://www.bilibili.com/video/BV1Yt1RzrEXm/)
- 本轮 Python 与官方 Godot 4.6.3 全量测试 176/176 通过。最新独立评测的软件 SHA-256 为 `3b3e6fa8dba82c8cfebb9dbf926f94796e90cd2e165d379d088b4623ffe633b0`。历史开发集 `07015f1c` 与 `88b6e037` 分别保留归档，本轮程序化成绩独立登记。[外部验收手册](../docs/external_acceptance_playbook.md)

### 企业对标的本机替代验证

| 项目 | 本机结果与口径 |
| --- | --- |
| RTX 4060 Laptop GPU | Ollama Qwen3-8B 热服务。1 并发 P50/P95 26.6/12156.9 ms；4 并发 P50/P95 34.3/6672.5 ms；8 并发 P50/P95 50.8/5889.4 ms。长稳 200 次，模型调用 50 次，传输错误 0，P50/P95 29.9/13417.6 ms。上游真实 HTTP 503 时确定性校验保留，修复返回 `LLM_SERVICE_UNAVAILABLE`。统计包含无需模型的请求，未测冷启动，`dgx_spark_verified=false`。 |
| `PROXY_BASELINE_ONLY` | 30 个登记 PCK，随机探索与 LevelProof 均检出 12/12 个绕路及顺序违规，6 个阴性对照分别误报 0 与 0。40 构建（10 场景 × 4 轮）的快照断言共 35 行需改写，声明契约改写 0 行。真实归档构建生成保锁 Diff 并完成双侧回放。 |
| 程序化陌生拓扑 | 16 图 48 题。Stage A 行为匹配 48/48，完整契约匹配 28/48，完整契约单列结构化锁定字段。Stage B 检出 36/36 个违规，阴性误报 0/12，引擎一致 48/48。Stage C 各组成功修复 single_shot 1/36、best_of_n 5/36、rule_search 20/36、cegis 18/36、hybrid 20/36，共 64 个通过 Godot 推演。实际请求 `OrderedEditSelection` 共 0 次。冻结版开发对照 dev-canal-order 另行实测了菜单及 Godot 回放。 |
| 《红沙劫》同作者只读审计 | 真实主场景返回 `SCOPE_INSUFFICIENT`，列出 `RedSandTrial` 和 `trial.gd`。路点与挡板逻辑的隔离投影检出顺序与资源两类死锁，2/2 个保锁 Diff 通过 Godot 复核。原工程按只读方式接入。 |
| 加速 CI | 20 次连续真实本地提交，0/16 误报。严格计时退出码 3，隔离加速后违规提交阻断退出码 2，独立补丁分支退出码 0。双确认是流程控制输入，14 天真实观察仍待进行。 |

这些数据限定在本地一致性与公开 Demo 核验。商业授权软件、外部独立团队、人工盲测和 DGX Spark 实体机各自仍需独立验收。赛事正式提交状态以官方回执为准。[逐项 JSON 证据](../docs/enterprise_evidence/fast_alternative_summary.json)

[MIT 源码](../LICENSE)
