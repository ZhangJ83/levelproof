# Signal Dispatch 独立接入

将 ZIP 解压到新目录。game 是可独立提交的 Godot 工程，verifier 是本次固定版本的 LevelProof 命令行工具。若需独立复核文件，从可信发布方取得整包 SHA-256，再核对 manifest.json 中的逐文件摘要。运行需要 Python 和官方 Godot 4.6.3。

在解压目录执行：

```powershell
$game = (Resolve-Path game).Path
$verifier = (Resolve-Path verifier).Path
$godot = 'C:/tools/Godot_console.exe'
$pin = (Get-Content manifest.json -Raw | ConvertFrom-Json).approved_game_script_sha256
python -m pip install -r verifier/requirements.txt
Push-Location $verifier
try {
    python cli.py ci-check --repo $game --project . --approved-script-sha256 $pin --godot-bin $godot --all --out ../observe
    python -m examples.signal_dispatch.verify --project-source $game --approved-runtime-sha256 $pin --godot-bin $godot --out ../reproduction
} finally {
    Pop-Location
}
```

游戏可以用方向键排队、空格派发。验证工具在独立副本检查正常版、绕路版和低电量版，并生成带锁的可审阅补丁。所有记录写入 observe 和 reproduction。

团队 CI 可在检出游戏后，从受控位置加载固定的 verifier，调用同一个 ci-check 命令。将 --all 换成 --base 和 --head，并把游戏仓库目录传给 --repo、项目相对路径传给 --project。运行时摘要取自独立保存的已批准清单。归档观察报告，待真实观察窗口和审批条件满足后再配置阻断。随包 verifier/deploy/ci 内提供现有平台模板，独立仓库接入时按上述目录替换检出和命令参数。
