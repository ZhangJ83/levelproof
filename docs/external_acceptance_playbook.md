# LevelProof 外部验收操作手册

## 独立接收

1. 由验收方指定保管人和独立审核者。保管人分别保存软件、待测语料、标签和商业平台凭据，将软件清单 SHA-256 和试验协议预先登记。本轮冻结软件为 [3b3e6fa8](enterprise_evidence/blind_review/evaluation-software-3b3e6fa8.zip)，以登记的全长 SHA-256 为准。
2. 在干净目录解压评测包，运行 `python -m pip install -r requirements.txt` 和 `python -m eval.benchmark_v2.protocol`。比对控制台、包内 `evaluation-release.json` 和提前登记的摘要。历史 `07015f1c`、`88b6e037` 可用同名包分别复算。
3. 登记 Godot 4.6.3 完整版本、可执行文件摘要、模型服务和模型摘要。保留真实回复、轨迹、PCK SHA-256 和未决状态。

## 正式验收步骤

| 闸门 | 执行与证据 |
| --- | --- |
| DGX Spark | 在实际 Spark 主机用严格默认档运行 [DGX 脚本](../deploy/dgx-spark/README.md)，登记主机身份、模型镜像、冷启动、并发、长稳、OOM 和内存采样。单卡替代档固定 `dgx_spark_verified=false`。 |
| 商业同场 | 保管人锁定双方共用的 PCK 或 Unity 派生包和哈希。约定分配、每题时限、检测判据和删失规则。归档逐场授权会话、回放、配对数据及缺失对。见 [商用同场资料](enterprise_evidence/commercial/README.md)。 |
| 独立盲测 | 由评审独立标注，以保管人登记的题库摘要为解封依据。按 [封存与评分规程](enterprise_evidence/blind_review/README.md) 运行 Stage A、B、C。Stage A 编译 `ordered_pass` 谓词，Stage C 在菜单可用时请求 `OrderedEditSelection`，可从 `requested_response_schemas` 核对。 |
| 工程接入 | 请独立团队选定工程并授权读取，从只读场景准入开始。登记可抽取规则、拒绝项、修复审核和引擎回放。离散投影的假设须由工程团队确认。 |
| CI 门禁 | 保留至少 14 个自然日和 20 次不同提交的观察归档。独立确认和误报归因使用真实身份与证据。受保护目录保存索引、审查数据和策略摘要。误报率须严格低于 2%，补丁走独立审查分支。 |

按各自软件摘要归档历史开发集、本地程序生成集、商业授权会话和 Spark 实测。验收表列出缺失值和未独立复核的指标。

[本地验证方案](fast_alternative_acceptance_plan.md) · [当前工程状态](enterprise_status.md)
