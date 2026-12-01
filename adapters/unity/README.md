# LevelProof Unity 比较宿主

把 [适配目录 ZIP](../../docs/enterprise_evidence/commercial/unity-host-adapter-v1.zip) 中的 `LevelProofUnity` 复制到 Unity 项目的 `Assets`。该目录包含 40 个登记关卡的可玩输入、组件、编辑器安装器和对象清单。使用 Unity 2022.3 LTS 或 Unity 6 作为接入目标。

1. 在编辑器选 **Tools → LevelProof → Create Comparison Host**。安装器注册标签、生成场景和测试镜头，并将场景加入构建列表。重复运行会生成新的独立场景。
2. 在宿主场景按 GameDriver 许可证配套说明安装 Agent。确保 **Active Input Handling** 支持旧输入和 IMGUI 键盘路径。使用键盘可先走一遍，方向键或 WASD 移动，R 重置。
3. 构建 Windows Player。两方使用同一实际执行包，保存包摘要、Unity 与 GameDriver 版本、构建日志和采集轨迹。以 `LevelProofComparison.exe --levelproof-case <case-id>` 选择关卡，无须改变代码或重建。

[Unity 场景保存 API](https://docs.unity3d.com/6000.0/Documentation/ScriptReference/SceneManagement.EditorSceneManager.SaveScene.html) · [GameDriver Unity SDK](https://github.com/GameDriver-io/gdio.unity_api.doc)

## GameDriver 断言入口

宿主对象名和 Tag 同为 `LevelProofHost`。组件全名为 `LevelProof.UnityPort.LevelProofHost`，可读 `CaseId`、`LevelSha256`、`GodotPckSha256`、`CurrentStep`、`CurrentX`、`CurrentY`、`CurrentEnergy`、`Keys`、`Pickups`、`OpenedDoors`、`GoalReached`、`BlockedReason` 或完整的 `StateJson`。先等待 `CaseId` 就绪，再采集初始快照和每次按键后的快照。

```csharp
const string host = "//*[@name='LevelProofHost']/fn:component('LevelProof.UnityPort.LevelProofHost')";
string caseId = api.GetObjectFieldValue<string>(host, "CaseId");
int energy = api.GetObjectFieldValue<int>(host, "CurrentEnergy");
string stateJson = api.GetObjectFieldValue<string>(host, "StateJson");
```

`GameDriverObjects.json` 列出每个关卡的坐标、对象名和标签。对象上的 `LevelProofObjectMetadata` 暴露 `kind`、`gridX/gridY`、`objectId`、`zone`、`keyId`、`allowedDirection` 和 `moveCost`。拾取后物件禁用，门打开后禁用，状态快照保留已拾取和已打开的 ID。GameDriver 测试可根据场景定义读取状态或使用同一按键路径采集证据。[GameDriver 字段与属性读取 API](https://github.com/GameDriver-io/gdio.unity_api.doc/blob/main/gdio.unity_api.v2/ApiClient/GetObjectFieldValue.md)

## 本机验收范围

原 .NET 回放和新 Unity 数据投影分别对同一批 40 关、168 条轨迹、2,833 步通过逐字段核对。Roslyn 在 Unity 条件符号开启时对七个 C# 文件做语法解析。Unity API 编译、编辑器运行、Windows Player 构建和 GameDriver 实际会话仍待有许可的环境核验。[本机验证证据](../../docs/enterprise_evidence/commercial/unity-host-local-control-v1.zip)

## 复现本机 C# 对齐

解压 [40 个关卡的 Godot 主持包](../../docs/enterprise_evidence/commercial/gamedriver-engine-port-control-v2.zip) 到隔离目录。以下命令在 Windows PowerShell 从项目根目录运行。替换 `$fixtures` 为解压目录。

```powershell
$fixtures = 'C:\path\to\gamedriver-engine-port-control'
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$runner = Join-Path $env:TEMP 'LevelProof-ReplayControl.exe'
$observations = Join-Path $env:TEMP 'LevelProof-csharp-observations.json'
& $compiler /nologo /warnaserror "/out:$runner" /r:System.Web.Extensions.dll (Resolve-Path 'adapters/unity/GridSimulation.cs').Path (Resolve-Path 'adapters/unity/ReplayControl.cs').Path
if ($LASTEXITCODE -ne 0) { throw 'C# compilation failed' }
& $runner $fixtures $observations
if ($LASTEXITCODE -ne 0) { throw 'C# replay failed' }
python (Join-Path $fixtures 'check_engine_trace.py') $observations
```

本机 .NET Framework 控制结果为 40 个关卡、88 条轨迹和 742 次动作均一致。控制范围是参考轨迹覆盖的状态和阻挡原因。Unity 场景加载、渲染、GameDriver 插件和商用配对仍需在对应宿主运行并留存实际构建日志。[C# 实测轨迹与摘要](../../docs/enterprise_evidence/commercial/gamedriver-csharp-parity-v2.zip)

另用原始 PCK 补测 80 条非计分轨迹，共 2,091 步。C# 与 Godot 全部一致，覆盖撞墙、剩余能量不足、单向机关、锁门、步数耗尽及到达终点后的输入。[扩展控制记录](../../docs/enterprise_evidence/commercial/gamedriver-csharp-extended-control-v2.zip)
