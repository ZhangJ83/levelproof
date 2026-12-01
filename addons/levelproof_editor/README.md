# LevelProof Godot 4.6 编辑器面板

将 `addons/levelproof_editor` 复制到 Godot 工程，在「项目设置 → 插件」启用 LevelProof。启动编辑器前，将 `LEVELPROOF_ROOT` 指向安装好 Python 依赖的 LevelProof 工作目录。需要指定 Python 环境时，可设置 `LEVELPROOF_PYTHON` 为解释器路径。

保存受支持的 2D 关卡，打开场景并点「LevelProof 验证」。默认从场景旁读取同名 `.contract.json`，也可在面板输入其他 `res://...` 契约。工具只读取已保存的场景，标出绿色见证和红色反例，显示待审补丁。异步检查结束后，可以继续在原编辑器中查看结果。源文件由设计者自行改动。

例如从 `pilot/godot` 打开 `res://levels/amber.tscn`，将 `pilot/contracts/amber.json` 复制为同目录 `amber.contract.json`。节点坐标采用 Labyrinth Relay 的网格原点与格宽。其他场景或含动态 3D 逻辑的源码会返回适配器范围判断。

