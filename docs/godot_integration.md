# Godot 4 接入与场景预检

LevelProof 使用 Godot 4 的网格关卡规则和真实导出 PCK 重放。Labyrinth Relay 和 Signal Dispatch 的工程可以作为接入示例。[Labyrinth Relay](../pilot) · [Signal Dispatch](../examples/signal_dispatch/README.md)

## 场景和规则

场景根节点为 `Node2D`，挂接审核过的 `res://game.gd`，并以 `lp_rules` 元数据引用项目内的 JSON 规则。直接子节点使用 `lp_group`、`lp_id`、`lp_x` 和 `lp_y`。支持网格标记 `lp_tile`、实体标记 `lp_entity` 和区域标记 `lp_zone`。同一场景中的 `lp_id` 应唯一并随节点修改长期保留。路径和备注随源码变动时可重新生成验证报告。

现有适配覆盖这两份经审核的脚本配置。TileMapLayer、GridMap、实例化子场景、自动加载和自由物理需要相应适配及重放证据。预检拒绝这些超出当前声明范围的资源。

## 定位场景问题

在 LevelProof 根目录运行，按需在 Godot 中打开对应场景。

```powershell
python cli.py godot-preflight --project pilot/godot --scene res://levels/amber.tscn
```

结果为 `IN_SCOPE` 时，可继续运行 `godot-check`。预检只读场景和规则。结果为 `SCOPE_INSUFFICIENT` 时，`unsupported_nodes` 给出可定位到的场景资源、文件行号、节点路径、节点类型与原因。可在 Godot 场景树按节点路径定位。处理 `MISSING_OR_DUPLICATE_STABLE_ID` 时，补齐缺失的 `lp_id` 或人工确认重复 ID 的归属。CI 观察报告会保留同一份结构化诊断。

第二项目加载的运行时通过 `--approved-script-sha256` 使用预先审核的摘要。工程师视图给出两套项目各自的完整命令。[工作台](studio.md) · [CI 接入](../deploy/ci/README.md)



## 补齐稳定 ID

先预览拟新增 ID，记录输出中的 `before_sha256`，再指定该摘要确认写入。以下以 Amber Gallery 为例。

```powershell
python godot_tag_ids.py --project pilot/godot --scene res://levels/amber.tscn
python godot_tag_ids.py --project pilot/godot --scene res://levels/amber.tscn --apply --expected-scene-sha256 '<before-sha256>'
```

工具使用当前场景资源和节点路径生成初始 ID。写入后的 ID 随节点保留，重命名后再次运行会继续用原 ID。已存在的 ID 原样保留。重复或无效的 ID 需按关卡契约的引用关系人工确认。写入前重新检查摘要，场景或元数据超出适配范围时返回诊断。

Signal Dispatch 使用同一命令和该项目的 `--approved-script-sha256`。本机控制验证在独立 Amber 场景副本完成。[写入、重命名和 Godot 复核证据](enterprise_evidence/godot_tag_control.json)


## 重放中的触发顺序

当前审核过的两个 Godot 运行时会在每步记录实际发生的 `triggers_fired`。事件包括扣除格子耗能、新拾取的钥匙或补给、首次开门、当前落点的区域标记和达成目标。重叠区域按名称排序。事件顺序与同一步的坐标、电量和阻塞原因一起进入一致性比较，报告会保留首个偏差步与偏差字段。

历史运行时的归档证据使用 `state-only` 协议。当前构建使用 `state+triggers-v1`。控制场景中，提前记录终点事件仍会被定位到偏差步。[实机复核记录](enterprise_evidence/godot_trigger_control.json)
