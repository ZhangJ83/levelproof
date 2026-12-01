# Signal Dispatch

Signal Dispatch 是可独立打开的 Godot 4 回合调度小游戏。方向键或 WASD 将命令加入队列，退格撤销，空格执行整条路线，R 重置。调度目标是拿到通行证，经过信号站并抵达交货门。

## 接入 LevelProof

打开 project.godot 运行游戏。也可以用已归档的 PCK 在 Godot 4.6.3 中启动。

```powershell
godot --main-pack signal-dispatch.pck
```

从 LevelProof 根目录执行以下观察命令。先核对 .levelproof/runtime.sha256 来自受信任的工程版本，并确认该脚本实现了当前受支持的网格语义。实际团队 CI 应把批准的哈希放在受保护的变量里，避免从待审代码当场重新生成信任配置。

```powershell
$runtime = (Get-Content examples/signal_dispatch/.levelproof/runtime.sha256 -Raw).Trim()
python cli.py ci-check --repo examples/signal_dispatch --project . --godot-bin C:/tools/Godot.exe --all --approved-script-sha256 $runtime --out dispatch-observe
python -m examples.signal_dispatch.verify --godot-bin C:/tools/Godot.exe --out dispatch-reproduction
```

关卡通过 `lp_id`、地形和实体标记、规则 JSON 与场景契约 YAML 接入。通用 Godot 适配器接受显式批准的自包含网格运行时哈希，两个游戏共用同一个 Python 验证内核。未批准的脚本、运行时修改和替代项目的 autoload 都返回范围不足。重放覆盖方向移动、资源变化、钥匙、门和终点。批量排队操作由独立 Godot 输入测试核验。

## 从发布包接入独立目录

独立接入可直接使用同时含游戏和固定验证器的 [完整接入包](../../docs/enterprise_evidence/signal_dispatch/signal-dispatch-onboarding.zip)。[干净目录实测](../../docs/enterprise_evidence/signal_dispatch/onboarding-local-evidence.zip)记录了实际 Godot 重放、正反补丁和 Git 变更触发。



将 [源码包](../../docs/enterprise_evidence/signal_dispatch/signal-dispatch-source.zip) 解压到独立目录，并从可信的 LevelProof 安装目录运行。以下命令使用 LevelProof 中已批准的运行时哈希和先前安装的 Godot。将路径换成实际位置。

```powershell
$project = 'C:/work/signal-dispatch'
$godot = 'C:/tools/Godot_console.exe'
$pin = (Get-Content examples/signal_dispatch/.levelproof/runtime.sha256 -Raw).Trim()
python -m examples.signal_dispatch.verify --project-source $project --approved-runtime-sha256 $pin --godot-bin $godot --out C:/work/dispatch-reproduction
python cli.py ci-check --repo $project --project . --godot-bin $godot --approved-script-sha256 $pin --all --out C:/work/dispatch-observe
```

接入项目已有 Git 历史时，用 `--base <SHA> --head <SHA>` 代替 `--all`，并在干净的头提交运行。观察报告记录实际提交和变更路径。发布源码和 PCK 均使用已批准的运行时。[独立目录复测归档](../../docs/enterprise_evidence/signal_dispatch/reproduction-evidence.zip)

## 已验证结果

| 控制构建 | 判定 | 实际 Godot 回放 |
| --- | --- | --- |
| 正常调度 | PASS | 一致 |
| 打开绕过信号站的捷径 | FAIL_INTENT | 一致 |
| 初始电量降至 3 | FAIL_DEADLOCK | 一致 |

本地补给修复保留电量设置并通过回放。改回初始电量的候选触碰锁字段，无法进入补丁审阅。三种变体的自动验收耗时记录在 evidence.json。人工接入时间、团队 CI 窗口和独立评审结果由正式试点记录。

