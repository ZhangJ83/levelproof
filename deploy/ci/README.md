# CI 观察与规则阻断接入

`cli.py ci-check` 从 Git 变更或显式文件列表选择已登记的 Godot 契约，输出 `summary.json`、逐契约的 `observations/*.json` 和 Markdown 摘要。Git 模式比较共同祖先和当前头提交，并检查当前工作树与头提交一致。显式变更模式适合本地验证，结果缺少可计入团队历史的提交凭证。

## 契约登记

示例登记在 `.levelproof/contracts`。每个 YAML 文件对应一个关卡，`id` 要与 Godot 关卡规则文件中的 `level_id` 一致。配置声明 `scene`、仓库相对的 `watch` 路径和谓词 v2。可用模式为 `OBSERVE` 和 `DISABLED`。引擎、适配器以及 Godot 项目或导出配置发生变更时会影响同一工程内的契约。未映射的关卡资产单独列在摘要。

```powershell
python cli.py ci-check --project pilot/godot --godot-bin C:/tools/godot_console.exe --changed-file pilot/godot/levels/crosswind.json --out levelproof-report
```

CI 使用 `--base` 和 `--head` 传入真实提交。每次使用新的报告目录。观察结果和范围错误留在归档，判定不阻断合并。可以显式启用 `--allow-repair`。当确定性失败与 Godot 同步，且契约提供修复意图时，工具才尝试生成候选补丁并在隔离副本复核。未配置模型或上游调用失败时仍会保存确定性结果与重放，修复状态单列。

## 归档 Godot 关键帧

在具有图形显示的运行器上传入 `--capture`。同一个导出 PCK 会重放已验证轨迹，优先截取死锁或绕路，其次选通关见证。只有渲染轨迹与无界面轨迹逐步相同时，起点与末帧 PNG 才会复制到 `captures/<关卡 ID>/`。逐关 JSON 记录采样步数、构建哈希和每张图的 SHA-256。截图不可用时，确定性判定与原轨迹继续归档。

GitHub 和 GitLab 示例使用 Xvfb 与软件渲染。当前本机已验证死锁、绕路各一条。请通过最终帧结合回放证据核对判定。[本机截图验证](../../docs/enterprise_evidence/ci_captures/README.md)

## 受保护的规则阻断

正式观察达到准入条件后，负责人可在受保护的 CI 配置中登记单条规则。规则 ID 包含规范化谓词的 SHA-256。仓库内 YAML 仍登记 `OBSERVE`，治理配置独立保存。CI 加载真实归档和团队证据后重新判断准入，随后核对检出工作树中的契约文件 SHA-256。

`--gate-policy` 指向检出目录之外的只读 JSON 文件。其 SHA-256 由受保护配置通过 `--gate-policy-sha256` 传入。JSON 包含以下字段。

| 字段 | 内容 |
| --- | --- |
| `observation_index` 和 `observation_index_sha256` | 同目录下观察索引的相对路径和 SHA-256。索引中的归档也随附。 |
| `team_evidence` 和 `team_evidence_sha256` | 同目录下团队确认、QA 归因和独立补丁评审记录的相对路径及 SHA-256。 |
| `promotions` | 每项包含 `rule_id`、`contract_sha256`、`owner`、`decision_ref`。契约哈希使用运行器检出后的原始文件字节。 |

在受保护任务中从可信的 LevelProof 安装目录执行 `cli.py ci-check`，以 `--repo` 指向检出目录，传入真实 `--base` 和 `--head`，并加入上述两个策略参数。由项目维护者管理可信执行程序、策略、批准记录和状态检查。只读观察模板可继续运行观察。重放工程应位于隔离的 CI 运行器。

- 退出码 `0` 表示观察完成，或命中的已准入规则均通过。
- 退出码 `2` 表示已准入规则被实际 Godot 回放证实违反。
- 退出码 `3` 表示策略、工作树或重放证据不足。工单可按此单独归类。
- 撤销已准入规则时，从受保护策略移除对应条目并更新哈希。停用最后一条规则时移除两个策略参数。

真实归档目前未达到准入门槛，公开分支仍处于观察模式。

## 平台模板

- `github-observe.yml` 从 PR 头提交运行并生成 GitHub 作业摘要、报告归档。模板使用只读仓库权限。[GitHub 作业摘要](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands#adding-a-job-summary)
- `gitlab-observe.yml` 使用合并请求变更基线与当前提交，产出合并请求流水线日志及报告归档。[GitLab 合并请求变量](https://docs.gitlab.com/ci/variables/predefined_variables/#predefined-variables-for-merge-request-pipelines)

GitHub 留言使用 `github-observe-comment.yml`。把它与只读的 `github-observe.yml` 安装到默认分支的 `.github/workflows/`，并保留 `deploy/ci/github_comment.py`。有留言权限的作业从默认分支运行，按当前 PR 头提交和 GitHub 归档摘要提取状态。留言只包含已登记的状态与运行链接，同一次运行重复触发时跳过已有机器人留言。GitLab 模板将同一摘要输出到合并请求流水线日志。现有公开试点的观察历史可与新格式归档一起进入规则准入核查。准入索引需要平台提供的归档哈希和真实提交，控制实验请独立归档。

GitHub 留言模板通过本地控制，仍待有默认分支部署权限的项目接入并实测。[GitHub 工作流事件](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run)

本地模板在解包前校验 Godot 4.6.3 Linux x86_64 官方 ZIP 的 SHA-256。GitLab 脚本已在模板声明的 Linux 镜像中对隔离仓库的两个真实本地提交运行，Amber 的死锁、回放和截图全部通过对应检查。此本地证据不计入正式 CI 观察记录。[Godot 官方包摘要](https://github.com/godotengine/godot-builds/releases/expanded_assets/4.6.3-stable) · [Linux 控制证据](../../docs/enterprise_evidence/ci_gitlab_local_container.zip)

## 本地验证

Crosswind 配置变更仅选中该契约，同时列出了无映射的 maps 文件。隔离 Git 仓库中的 Amber 初始能量退化产生确定性死锁，Godot 实际重放一致，未配置模型时状态为 `LLM_SERVICE_UNAVAILABLE`。控制归档完整经过准入读入器，未计入团队观察窗口。

