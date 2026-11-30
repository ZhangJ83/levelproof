# LevelProof · 创作手记

## 1. 项目定位与解决的问题

策划在上线前调整关卡数值或机关方向（如将过桥耗能从 `1` 改为 `2`，或把北房出口设为单向门 `↑`）时，常引发隐性死锁。若直接让通用自动修复工具去“修到能通关”，往往会撤回策划刚调高的参数，或在要求“只能走下路”时误把起始能量全局拉高，从而暗中打通桥路或北侧隐蔽走廊，违背关卡原本的玩法意图。

LevelProof 将策划改动锁定为 `locked_fields`，把自然语言设计意图编译为 6 类可确定性验证的原子谓词（`solvable`、`locked_fields`、`must_pass_zone`、`only_pass_zone`、`require_distinct_routes`、`max_edit_cost`），并用「有界 BFS 验证器 + CEGIS 反例回传」生成可回放、可导出复现包的最小补丁。

## 2. 核心技术实现

* **确定性状态引擎（`core/engine.py`）**：以 `(x, y, energy, pickup_mask, key_mask, zone_mask)` 为规范状态并绑定 `random_seed`，保障同一 `(initial_state, random_seed, action_sequence)` 在任意环境 100% 复现。
* **严格三值搜索语义（`core/verifier.py`）**：`bfs_search` 严格区分 `SAT`、`UNSAT`（队列穷举清空）与 `UNKNOWN`（达到 `max_nodes` 上限，一律拒绝通过）。`only_pass_zone` 通过“经过目标区 `SAT` + 禁用目标区穷举 `UNSAT`”两步证明排除绕行逃逸路径；`require_distinct_routes` 分别禁用对方特征区，证明两条路径完全独立。
* **7×7 双基准关卡（`maps/`）**：
  * `map01_energy_bridge.json`：含中路桥（`bridge_route`）、下路沼泽绕行（`lower_route`）与北侧隐蔽走廊（`north_corridor`），演示同一坏改动的“保住双路线”与“下路唯一解”双意图分流。
  * `map02_key_oneway.json`：红锁门、北侧钥匙房与锁定单向门，验证离散逻辑软锁下通过打通西侧密道（`west_passage`）完成无数值依赖的修复。
* **三栏暗色工程 Web 工作台（`app/server.py` + `app/static/index.html`）**：支持修改参数/画布点击改坏、编译并勾选确认谓词、双视角及独立双轨迹 Canvas 2D 回放、查看 CEGIS 反例折叠卡与 Diff 高亮，以及一键导出 Track C `repro_bundle.json`。

## 3. 8 任务 × 4 组消融实验实测结果

在 8 个标准任务（`eval/tasks.json`，覆盖图 1 的 5 种组合与图 2 的 3 种组合）上分别运行离线参考基线（`eval/ablation_offline.json`）与本机 Ollama `qwen3:4b`（`LLM_JSON_SCHEMA=1`, `LLM_REASONING_EFFORT=none`）四组真实模型消融实验（`eval/ablation_live.json`，G4 关闭兜底候选池以纯测 CEGIS 能力）：

### 3.1 真实模型四组消融对照表（`qwen3:4b`，`allow_fallback=False`）

| 实验组 | 联合通过率 | 通关率 (`solvable`) | 锁字段保持率 | 意图满足率 | 平均轮数 | 单次验证耗时 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `G1_solvable_only`（仅验通关） | 2/8 (25.0%) | 50.0% | 100.0% | 25.0% | 2.38 | 0.449 |
| `G2_direct_llm`（单轮直出，无验证器） | 1/8 (12.5%) | 25.0% | 75.0% | 12.5% | 1.00 | 1.563 |
| `G3_locked_no_intent`（锁字段无意图） | 1/8 (12.5%) | 25.0% | 75.0% | 12.5% | 2.25 | 0.425 |
| `G4_full_cegis`（全谓词 + CEGIS） | **5/8 (62.5%)** | **75.0%** | **100.0%** | **62.5%** | 2.25 | **1.907** |

### 3.2 离线确定性参考对照表（`eval/ablation_offline.json`）

| 实验组 | 联合通过率 | 通关率 (`solvable`) | 锁字段保持率 | 意图满足率 | 单次验证耗时 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `G1_solvable_pool` | 0/8 (0.0%) | 100.0% | 0.0% | 25.0% | 0.816 |
| `G3_locked_pool` | 3/8 (37.5%) | 100.0% | 100.0% | 37.5% | 1.253 |
| `G4_reference` | 8/8 (100.0%) | 100.0% | 100.0% | 100.0% | 1.209 |

### 3.3 诚实分析与端到端烟测

* **消融结论**：无验证器时 4B 模型单轮直出（`G2`）仅通过 1/8（12.5%），频繁出现能量算错、触碰锁定字段或破坏路径意图；引入确定性反例与全谓词闭环后（`G4`），纯模型自主修正率提升至 **5/8 (62.5%)**，锁字段保持率达到 **100.0%**，且单次完备验证耗时仅 **1.907 ms**。
* **G4 未通过样例分析**：`m1_t1`（第 1 轮触发桥路逃逸后在高温重试下偏离为 `set_tile`）、`m2_t1`（第 1 轮触碰锁定单向门后第 2–3 轮返回空操作列表）与 `m2_t3`（同时打通 `(1,2)` 和 `(2,2)` 导致绕开 `west_passage` 报 `FAIL_INTENT`）。在无思维链模式（`reasoning_effort=none`）下，4B 参数模型对复合空间推理仍存在能力上限；若在交互模式中开启已验证候选池兜底（`live_smoke.py`），`lower_only`、`both`、`one_way` 三个端到端展示案例全部一次编译准确并验证通过（证据见 `submission/levelproof-live-smoke.json`，其中 `both` 为模型第 1 轮自主提案通过，`lower_only` 与 `one_way` 由模型从通过验证的候选中选出最终方案）。

## 4. 单台 NVIDIA DGX Spark 本地私有化部署方案

在 `deploy/dgx-spark/` 与根目录 `compose.spark.yaml` 提供了基于 `lmsysorg/sglang:latest-cu130` + `Qwen/Qwen3-8B`（启用 `--reasoning-parser qwen3` 与 `LLM_JSON_SCHEMA=1`）的单机编排方案，使工作室未上线关卡数据全程停留在本地内网。当前已通过 `docker compose config --quiet` 校验与 LF 换行检查，**尚未在 DGX Spark 实体真机实测**。

## 5. AI 工具与模型来源声明

* **基础模型**：目标模型为 `Qwen/Qwen3-8B`（DGX Spark / 云端 OpenAI 兼容配置）；本次本地消融与烟测使用 Ollama `qwen3:4b`（Q4_K_M）完成实测。
* **工程辅助**：代码编写、重构与测试用例编写使用了 AI 编程助手辅助完成，所有核心状态机、单元测试（`pytest` 8/8 通过）、消融日志与烟测 JSON 均在本地环境真实执行验证。

## 参赛链接

- [魔搭创空间 · 在线演示](https://modelscope.cn/studios/yingchu/levelproof)
- [GitHub · MIT 开源代码](https://github.com/ZhangJ83/levelproof)
- [149 秒演示视频（MP4）](https://raw.githubusercontent.com/ZhangJ83/levelproof/main/assets/levelproof-demo.mp4)

![公开创空间最终截图](https://raw.githubusercontent.com/ZhangJ83/levelproof/main/assets/levelproof-final.png)
