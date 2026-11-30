# LevelProof 消融实验报告（模式：`live`，模型：`qwen3:4b`）

| 实验组 | 联合通过率 | 通关率 (`solvable`) | 锁字段保持率 | 意图满足率 | 平均轮数 | 单次验证耗时 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| G1_solvable_only | 2/8 (25.0%) | 50.0% | 100.0% | 25.0% | 2.38 | 0.449 |
| G2_direct_llm | 1/8 (12.5%) | 25.0% | 75.0% | 12.5% | 1.0 | 1.563 |
| G3_locked_no_intent | 1/8 (12.5%) | 25.0% | 75.0% | 12.5% | 2.25 | 0.425 |
| G4_full_cegis | 5/8 (62.5%) | 75.0% | 100.0% | 62.5% | 2.25 | 1.907 |

## 逐任务明细

| 任务 ID | 标题 | G1_solvable_only | G2_direct_llm | G3_locked_no_intent | G4_full_cegis |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `m1_t1_lower_only_cost2` | 图1-下路唯一(桥耗能2) | FAIL_DEADLOCK | FAIL_DEADLOCK | FAIL_PATCH_INVALID | FAIL_DEADLOCK |
| `m1_t2_both_routes_cost2` | 图1-双路独立(桥耗能2) | FAIL_INTENT | FAIL_DEADLOCK | FAIL_INTENT | PASS |
| `m1_t3_lower_only_cost3` | 图1-下路唯一(桥耗能3) | FAIL_INTENT | FAIL_DEADLOCK | FAIL_DEADLOCK | PASS |
| `m1_t4_both_routes_cost3` | 图1-双路独立(桥耗能3) | FAIL_DEADLOCK | FAIL_DEADLOCK | FAIL_DEADLOCK | PASS |
| `m1_t5_bridge_only_swamp_blocked` | 图1-桥路唯一(下路阻断) | PASS | FAIL_LOCK | PASS | PASS |
| `m2_t1_west_secret_return` | 图2-单向门锁死(西侧密道唯一返回) | FAIL_PATCH_INVALID | FAIL_PATCH_INVALID | FAIL_PATCH_INVALID | FAIL_DEADLOCK |
| `m2_t2_west_must_pass` | 图2-单向门锁死(取钥+西侧通路) | PASS | FAIL_INTENT | FAIL_PATCH_INVALID | PASS |
| `m2_t3_low_energy_and_oneway` | 图2-单向门+能量不足复合死锁 | FAIL_DEADLOCK | PASS | FAIL_DEADLOCK | FAIL_INTENT |
