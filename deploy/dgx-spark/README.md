# LevelProof · 单台 NVIDIA DGX Spark 部署方案

> **重要声明**：本方案基于 NVIDIA DGX Spark 官方 SGLang 操作规范。应用镜像已在本机 Linux x86_64 容器和模拟 Linux ARM64 容器实际验证。DGX Spark 实体设备的吞吐、延迟和长稳数据仍待采集。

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

## 应用镜像架构验证

使用 Docker Desktop 的 ARM64 模拟能力构建与运行应用镜像。三道关卡的确定性复现包与 Linux x86_64 一致，四角色工作台通过 16 项检查，重建容器后可继续读取确认和采纳记录。压测工具在该模拟环境返回退出码 2。验证范围为 CPU 应用、复现和账本。SGLang、GPU 和真机时延待在 Spark 上采集。[应用容器记录](../../docs/enterprise_evidence/docker_arm64_compatibility.json) · [ARM64 工作台记录](../../docs/enterprise_evidence/studio/container_deployment_arm64.json) · [Docker 多架构构建文档](https://docs.docker.com/build/building/multi-platform/)

## 在真机收集压测证据

由独立保管人生成正式请求集。导出器用原始答卷重建封存，并将 80 题实际变异后的关卡、确认谓词和搜索节点上限写入受控文件。文件不包含参考判定。请另行登记导出器打印的请求 SHA-256。

```bash
python -m eval.benchmark_v2.spark_requests --manifest /private/sealed/holdout.json \
  --expected-sha256 '<registered-holdout-digest>' --dev-manifest eval/benchmark_v2/dev.json \
  --custody /private/custody --out /private/spark-requests.json
```

在 DGX Spark 的 Linux 主机上执行压测，保留原始封存及请求导出。若需测容器冷启动，预先准备应用和镜像，模型容器保持停止。以下命令在仓库根目录运行。

```bash
docker compose -f compose.spark.yaml up -d --build --no-deps app
python deploy/dgx-spark/benchmark_spark.py --repair-requests /private/spark-requests.json \
  --request-sha256 '<registered-request-digest>' --compose-file compose.spark.yaml --start-model --out spark-report.json
```

封存请求走 `/api/repair/confirmed`，保留原始锁字段、编辑预算和搜索上限。每条压测记录带题号，包括长稳重复测试。请求导出和盲测封存的哈希一起写入报告。普通 JSON 请求数组也可用于排障，其输入范围标为 `provided_requests`。

`--start-model` 只尝试启动未运行的 Compose 模型服务。已经健康的模型记为热态，缺少从启动时刻开始的读数。容器冷启动时间受模型缓存状态影响，应在实验记录里注明权重是否已缓存。冷启动通过 `cold_start_verified` 单列。报告中的 `elapsed_ms` 是发起启动到首次观测到健康响应的时长，`container_to_ready_ms` 从 Docker 记录的容器启动时刻算起。启动期间发生容器重启时，冷启动记录无法通过核验。健康检查和指标使用相同的显式回环地址和端口，并与模型容器发布的端口核对。改了本机模型端口时同步指定 `--health-url` 和 `--metrics-url`。[Docker 端口发布说明](https://docs.docker.com/engine/network/port-publishing/)[NVIDIA 部署文档](https://build.nvidia.com/spark/sglang/instructions)

报告保存空载采样、1/4/8/16 路并发的逐请求结果、P50/P95 和内存采样峰值，再执行 8 路并发 200 次长稳测试。统一内存用量根据 Linux 主机内存估算。Spark 使用共享内存，驱动可能不给出 GPU 整卡内存读数。采集器也读取 `nvidia-smi` 的进程级数据，只累计本次模型容器的主机 PID。整卡与进程读数分别归档，任一读数缺失均用空值表示。[NVIDIA 关于统一内存与进程读数的说明](https://docs.nvidia.com/dgx/dgx-spark/known-issues.html)长稳报告核对容器身份、重启次数、OOM 标志和服务日志回执，再比较前后空闲窗口的活跃 KV token。可回收前缀缓存与活跃 KV 分开。缺少指标、日志或一致的容器身份时返回证据不足。[SGLang 指标说明](https://sgl-project.github.io/references/production_metrics.html)

正式封存压测要求报告的 `acceptance_checks` 全部为真。各档并发及长稳阶段都须实际得到模型响应。空载和各负载阶段都须有统一内存数据，且至少一项 GPU 内存指标在空载及每个负载阶段都有有效读数。负载峰值仅使用负载窗口内的采样。长稳期间须同时观察到运行中的请求与活跃 KV，再通过前后空闲时段的归零检查。应用返回 `model_activity`，记录尝试次数、完成次数及模型回复声明的身份。压测会先查询 SGLang 的 `/v1/models`，再核对每档负载中每条已完成的模型回复都声明 `Qwen/Qwen3-8B`。身份缺失、别名或混用其他模型均无法通过验收。此项核验服务报告的模型标识。无须修复的题目允许零请求；修复题没有模型完成记录、接口故障或模型降级都会使相应检查失败。封存请求的冷启动、模型工作或遥测证据缺失时，脚本保存报告并退出 3。热态或普通请求仍可用于排障。

正式封存压测在发请求前核对修复地址属于实际 Compose 应用，并在应用容器内解析 SGLang 服务名，确认地址属于同一测量中的模型容器。结束时重新核对应用身份、重启次数和连接。修复请求与遥测拒绝 HTTP 重定向和环境代理。本机 Docker 已验证正常绑定及错误端口拒绝。[本机控制](../../docs/enterprise_evidence/spark_app_binding_control.json)

## 模型服务不可用时

应用与模型独立启动。模型加载、重启或超时时，已确认的关卡契约仍可执行确定性验证。`POST /api/repair` 返回 `report` 和 `repair_status: LLM_SERVICE_UNAVAILABLE`，并保留原始关卡和反例。自然语言编译仍依赖模型。CI 先归档已选关卡的确定性结果与 Godot 回放，再尝试生成补丁建议。

可用 `docker compose --file compose.spark.yaml up --detach --build app` 单独启动应用，另一个入口是 `deploy/dgx-spark/docker-compose.yml`。两份配置默认使用 `python:3.12-slim`，也支持用 `LEVELPROOF_PYTHON_IMAGE` 指定可信镜像库的同版本镜像或固定摘要。本地 Linux x86_64 Docker 已分别验证两份配置。正常关、死锁和绕路的确定性判定一致，故障时无补丁落地。[容器验证记录](../../docs/enterprise_evidence/model_down_container.json)

本地还可复核 HTTP 503 和请求超时两种故障下的死锁与绕路，运行时需要安装开发依赖及 Godot 导出模板。

```powershell
python -m examples.signal_dispatch.check_model_down --godot-bin 'C:/Godot/godot.exe' --out './model-down.json'
```

故障由本机 HTTP 端点注入，Godot 构建和重放实际执行。结果记录了故障前的归档状态、CI 退出码、确定性响应及完整轨迹。[本地容灾实测](../../docs/enterprise_evidence/model_down_local.json)

参考：[NVIDIA DGX Spark SGLang Instructions](https://build.nvidia.com/spark/sglang/instructions)


## 单卡 CUDA 替代测量

从 Linux 仓库根目录执行。需要 Docker Compose、可见的 NVIDIA GPU 和支持该 GPU 的容器运行时。可用 `SGLANG_IMAGE` 指定与目标驱动匹配的镜像。命令会下载模型权重。

```bash
docker compose --file deploy/dgx-spark/docker-compose.yml up -d --build app &&
python3 deploy/dgx-spark/benchmark_spark.py \
  --hardware-profile alternative_cuda_host --alternative-engine sglang \
  --compose-file deploy/dgx-spark/docker-compose.yml --start-model \
  --repair-requests docs/enterprise_evidence/alternative_cuda_requests.json \
  --alternative-long-count 200 \
  --out alternative_sglang_report.json
```

单卡替代档记录容器镜像、启动计时和 GPU 指标，固定输出 `dgx_spark_verified=false`。本机 Ollama 热服务和 HTTP 503 对照可运行 `python -m eval.alternative_cuda_local`，要求已在 `127.0.0.1:11634` 加载 Qwen3-8B，并设置 `LEVELPROOF_GODOT_BIN` 指向本机工具目录。
