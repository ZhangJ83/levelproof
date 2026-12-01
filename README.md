# LevelProof (IntentPatch)

面向关卡策划调参引发隐性死锁的**意图保真回归测试与自动修复工具**：在不撤销策划原改动、不违背设计意图的前提下，通过「确定性有界状态搜索 + 结构化反例引导（CEGIS）」生成经验证、按候选影响范围排序的补丁与 Track C 可复现报告包。

## 3 分钟复用 Godot 验证

[在线创空间](https://modelscope.cn/studios/yingchu/levelproof) · [B 站实录](https://www.bilibili.com/video/BV1Yt1RzrEXm/) · [创作手记](https://www.modelscope.cn/posts/439566) · [DGX Spark 部署方案](deploy/dgx-spark/README.md)

安装 Python 依赖并准备 Godot 4.6.3 后，在仓库根目录运行。把 `godot` 换成你机器上的 Godot 控制台程序路径。

```bash
python -m pip install -r requirements.txt
python cli.py godot-preflight --project pilot/godot --scene res://levels/amber.tscn
python cli.py godot-check --project pilot/godot --godot-bin godot --scene res://levels/amber.tscn --contract pilot/contracts/amber.json --out amber-observation.json
```

示例使用已登记的网格运行时。接入自己的关卡时，先按接入指南标记格点、实体与区域，再把路径换成自己的场景和契约。预检可定位适配范围之外的节点和脚本。检查报告包含确定性判定、反例和实际 PCK 回放。[Godot 接入指南](docs/godot_integration.md)

## 核心工作流

```text
[加载 7×7 关卡 JSON] ─▶ [修改参数/地形并锁定] ─▶ [输入自然语言意图]
        │                                               │
        ▼                                               ▼
[Track C 基线回归]                             [意图编译器 -> 谓词卡片]
  输出 SAT/UNSAT/UNKNOWN + 最远轨迹               创作者勾选确认验收条件
        │                                               │
        └───────────────────────┬───────────────────────┘
                                ▼
                  [CEGIS Agent 补丁提案 (LLM)]
                                │
                                ▼
                  [确定性联合校验器 (BFS + 锁审计)]
                    ├─ 全部 PASS ─▶ 输出 Diff + 独立双轨迹回放 + 复现包
                    └─ 失败/UNKNOWN ─▶ 提取逃逸轨迹/阻塞点注入下一轮 (最多 3 轮)
```

## 快速启动与本地试玩

```bash
python -m pip install -r requirements.txt
python app.py
```

打开 `http://127.0.0.1:7860`：
* **无模型密钥**：页面默认处于离线模式，可直接使用「运行基线回归 (Track C)」、「画布改坏」与「离线预设演示」。
* **接入真实模型**：配置 OpenAI 兼容环境变量后重启，即可使用「编译意图」与「CEGIS Agent 修复」：
  * `LLM_API_KEY`：API 密钥（本地推理可设为 `local`）
  * `LLM_BASE_URL`：默认 `https://api-inference.modelscope.cn/v1`（Ollama 可设为 `http://127.0.0.1:11434/v1`）
  * `LLM_MODEL`：魔搭 API-Inference 默认 `Qwen/Qwen3.8-Flash-Next`。Spark 私有化方案仍使用 `Qwen/Qwen3-8B`，历史实验保留原模型记录。
  * `LLM_FALLBACK_MODELS`：可选，逗号分隔。魔搭默认依次尝试 `Qwen/Qwen3.5-35B-A3B`、`Qwen/Qwen3.8-27B`。设为 `off` 可关闭。

## 验证、CLI 与 8 任务消融实验

```bash
# 单元测试
python -m pip install -r requirements-dev.txt
python -m pytest -v

# 7×7 双基准场景与反例验证
python demo.py
python scenarios.py

# 8 任务离线对照与四组消融实验
python eval/run_ablation.py
# 接真实模型跑 G1-G4 消融（需先配置 LLM_API_KEY / LLM_MODEL）
python eval/run_ablation.py --live

# 极简 CLI
python cli.py baseline --level bridge
```

## 企业升级试点

- 新契约使用谓词 v2.0。历史 `must_pass_zone` 保留旧存在语义并输出警告。全称路线条件请使用 `all_win_pass_zone`。
- `pilot/godot` 是可玩的五关 Godot 4 试点。打开 `project.godot` 后按方向键或 WASD 移动，R 重开，通关后按 Enter 进入下一关。
- `python cli.py godot-check` 导出 PCK 并重放通关轨迹与反例。`godot-review` 在隔离副本生成逐步复核后的候选差异。
- 运行全套测试前安装 `requirements-dev.txt`，并使用 `LEVELPROOF_GODOT_BIN` 指定 Godot 4 控制台程序。
- 此前八项消融记录来自历史任务与谓词语义，现代 v2 契约结果单独记录。

## 单台 NVIDIA DGX Spark 部署方案

> 声明：已完成 Compose 配置校验，**尚未在 DGX Spark 实体真机实测**，不提供实机吞吐或延迟承诺。

在装有 Docker Compose 与 NVIDIA Container Toolkit 的 DGX Spark 主机执行：

```bash
bash start-spark.sh -d
# 或使用 deploy/dgx-spark/ 目录配置
cd deploy/dgx-spark && cp .env.example .env && docker compose up --build -d
```

服务就绪后访问 `http://127.0.0.1:7860`，或在容器内执行真实模型消融实验：

```bash
docker compose -f compose.spark.yaml exec app python eval/run_ablation.py --live
```

参考：[NVIDIA DGX Spark SGLang 操作指南](https://build.nvidia.com/spark/sglang/instructions)。
