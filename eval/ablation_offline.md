# LevelProof 消融实验报告（模式：`offline`）

| 实验组 | 联合通过率 | 通关率 (`solvable`) | 锁字段保持率 | 意图满足率 | 平均轮数 | 单次验证耗时 (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| G1_solvable_pool | 0/8 (0.0%) | 100.0% | 0.0% | 25.0% | 1.0 | 0.816 |
| G3_locked_pool | 3/8 (37.5%) | 100.0% | 100.0% | 37.5% | 1.0 | 1.253 |
| G4_reference | 8/8 (100.0%) | 100.0% | 100.0% | 100.0% | 1.0 | 1.209 |

## 逐任务明细

| 任务 ID | 标题 | G1_solvable_pool | G3_locked_pool | G4_reference |
| :--- | :--- | :---: | :---: | :---: |
| `m1_t1_lower_only_cost2` | 图1-下路唯一(桥耗能2) | FAIL_LOCK | FAIL_INTENT | PASS |
| `m1_t2_both_routes_cost2` | 图1-双路独立(桥耗能2) | FAIL_LOCK | PASS | PASS |
| `m1_t3_lower_only_cost3` | 图1-下路唯一(桥耗能3) | FAIL_LOCK | FAIL_INTENT | PASS |
| `m1_t4_both_routes_cost3` | 图1-双路独立(桥耗能3) | FAIL_LOCK | PASS | PASS |
| `m1_t5_bridge_only_swamp_blocked` | 图1-桥路唯一(下路阻断) | FAIL_LOCK | FAIL_INTENT | PASS |
| `m2_t1_west_secret_return` | 图2-单向门锁死(西侧密道唯一返回) | FAIL_LOCK | FAIL_INTENT | PASS |
| `m2_t2_west_must_pass` | 图2-单向门锁死(取钥+西侧通路) | FAIL_LOCK | PASS | PASS |
| `m2_t3_low_energy_and_oneway` | 图2-单向门+能量不足复合死锁 | FAIL_LOCK | FAIL_INTENT | PASS |
