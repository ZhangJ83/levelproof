---
license: mit
---

# LevelProof

关卡回归测试与修复的最小 Python 框架。

    python -m pip install -r requirements.txt
    python demo.py

离线示例验证原图卡关、搜索超限、锁字段，以及下路修复和桥路逃逸反例。
接真实模型时，设置 LLM_API_KEY，按需配置 LLM_BASE_URL 和 LLM_MODEL。
先调用 agent.repair_loop.compile_intent_to_predicates 并确认生成的谓词，再调用 run_cegis_repair。

## 本地试玩与验证

运行 `python app.py`，打开 http://127.0.0.1:7860。
`python scenarios.py` 验证两张地图，`python benchmark.py` 运行离线对照。
配置模型后可运行 `python benchmark.py --live --out benchmark_live.json`。

## 单台 DGX Spark 部署方案

当前已验证 Compose 配置可解析，未在 DGX Spark 真机运行。
在装有 Docker Compose 和 NVIDIA Container Toolkit 的 DGX Spark 上运行
`bash start-spark.sh -d`。首次启动需要下载模型，使用
`docker compose -f compose.spark.yaml logs -f model` 跟踪加载。
服务就绪后在设备浏览器打开 http://127.0.0.1:7860，生成并确认验收条件，再运行 Agent。
也可用 `docker compose -f compose.spark.yaml exec app python benchmark.py --live` 验证模型闭环。
SGLang 仅在容器网络提供 OpenAI 兼容接口，浏览器入口默认限本机。
模型和镜像可由 `SPARK_MODEL`、`SGLANG_IMAGE` 覆盖。
停止服务使用 `docker compose -f compose.spark.yaml down`，保留下载缓存卷。

参考 [NVIDIA DGX Spark SGLang 操作指南](https://build.nvidia.com/spark/sglang/instructions)。
