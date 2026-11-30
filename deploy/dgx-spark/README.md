# LevelProof · 单台 NVIDIA DGX Spark 部署方案

> **重要声明**：本方案基于 NVIDIA DGX Spark 官方 SGLang 操作规范编写，目前已完成 Docker Compose 配置语法校验，**尚未在 DGX Spark 实体真机上运行实测**，故不提供真机吞吐或延迟承诺。

## 选型与隐私闭环

* **推理栈**：`lmsysorg/sglang:latest-cu130` + `Qwen/Qwen3-8B`（启用 `--reasoning-parser qwen3` 与 `LLM_JSON_SCHEMA=1` 结构化约束输出）
* **为什么用 8B + 确定性校验器**：关卡空间搜索、逃逸路径排除与锁字段审计全部由毫秒级 BFS 验证器兜底，8B 模型仅负责意图编译与受限补丁提案，可将算力余量留给单机多关卡并发回归。
* **数据不出域**：所有未上线关卡 JSON 与参数表均停留在单台 DGX Spark 内网容器中，零公有云 API 调用与 Token 账单。

## 启动步骤

在已安装 Docker Compose 与 NVIDIA Container Toolkit 的 DGX Spark 主机上执行：

```bash
# 方式一：使用仓库根目录脚本
bash start-spark.sh -d

# 方式二：在 deploy/dgx-spark 目录启动
cd deploy/dgx-spark
cp .env.example .env
docker compose config --quiet
docker compose up --build -d
```

跟踪模型下载与 SGLang 就绪日志：

```bash
docker compose -f compose.spark.yaml logs -f model
```

就绪后在本机浏览器打开 `http://127.0.0.1:7860`，也可运行容器内 8 任务消融实验：

```bash
docker compose -f compose.spark.yaml exec app python eval/run_ablation.py --live
```

参考：[NVIDIA DGX Spark SGLang Instructions](https://build.nvidia.com/spark/sglang/instructions)
