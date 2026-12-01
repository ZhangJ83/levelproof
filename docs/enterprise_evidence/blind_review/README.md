# P2 独立盲测交接

这是待标注的 LevelProof 候选题库，共 20 张网格地图、80 个控制改动。包含不同几何布局的迷宫、钥匙与门、单向机关、能量和预算约束。六类配额按计划重叠，12 道节点预算边界题同时计入绕路类。

## 角色和材料

- 保管人留存 `custodian-corpus.json` 和其 SHA-256。由保管人选择是否采用此候选题库，或用独立种子、手工关卡重新生成并审定完整题库。
- 两位标注人分别获得 `reviewer-packet.zip`。两人独立核对意图、完整关卡数据、控制改动和节点预算，并填写 `labels.template.json`。解压后双击 `index.html` 可离线并排查看原图、改图、搜索预算和变更位置。原始结构化数据在 `inputs.json`，文本图在 `maps.md`。
- 每题填写谓词 v2、预期结果和依据。通关路径、反例路径、预期受阻状态或节点预算计算都可作为审定依据。若题意或标签配额有问题，留给保管人修订候选集后重新收集。
- 仲裁人独立审查争议工单，在 `resolutions` 按题号填写裁决和依据。未争议题直接保留双方一致的标签。三人应使用各自的参与者编号。
- 标注和仲裁完成后，在独立记录中登记封存的 `holdout_sha256` 与评测版本。留存原始三份输入，供核对 `seal.json` 中的文件哈希。程序验证记录一致性，人员独立性由保管人确认。

## 执行入口

软件冻结时，保管人运行 `python -m eval.benchmark_v2.protocol`，在受控记录中保存逐文件清单和总 SHA-256。正式的编译、验证和修复入口均要求该软件摘要；从同版本编译报告传递时延给修复评测。换行格式转换不会改变摘要。软件清单涵盖评测代码、编译与验证实现、Godot 回放、试点运行时和依赖声明。安装环境和模型版本按正式实验设置另行登记。

保管人可在可信 LevelProof 源码目录运行 `python -m eval.benchmark_v2.protocol --package ./evaluation-software.zip`，创建交付包。可从新目录解压并安装 `requirements.txt`，再核对 `evaluation-release.json` 内的文件清单和开发集摘要。包内没有封存题库、标注答案或本机配置。下文命令从解压目录运行，保管人仍应独立登记运行的软件摘要和另行封存的题库摘要。

正式评测由独立保管人在仓库之外生成和保存材料。当前仓库内的候选包仅供熟悉流程。正式地图和种子由保管人私下生成，开发人员在评测版本冻结前不接触。保管目录固定使用 `corpus.json`、`first.json`、`second.json` 和 `adjudication.json`，保留收到的原始字节。

```powershell
New-Item -ItemType Directory -Path custody
python -m eval.benchmark_v2.author_review --out custody/corpus.json
python -m eval.benchmark_v2.reviewer_packet --corpus custody/corpus.json --out reviewer-material
python -m eval.benchmark_v2.annotation worklist --corpus custody/corpus.json --first custody/first.json --second custody/second.json --out worklist.json
python -m eval.benchmark_v2.annotation seal --corpus custody/corpus.json --first custody/first.json --second custody/second.json --adjudication custody/adjudication.json --dev-manifest eval/benchmark_v2/dev.json --out sealed
python -m eval.benchmark_v2.run verifier --manifest sealed/holdout.json --expected-sha256 '<registered-digest>' --expected-software-sha256 '<frozen-software-digest>' --dev-manifest eval/benchmark_v2/dev.json --custody custody --out verifier-report.json
```

编译评测使用同样的封存参数，将 `verifier` 换成 `compiler` 并单独指定输出。正式编译输入使用题意、关卡和固定编辑预算，行为谓词参考答案只参与评分。修复消融使用同一份保管材料和编译报告。修复样本由仲裁结论决定，验证器漏检的违规题会在各组记录为失败的实验输入。三个正式入口都会用原始答卷重建并核对封存内容，同时检查基准地图和实际评测变体的跨分区重复。

Stage C 可在命令上附加 `--checkpoint /private/levelproof-trials.sqlite`。中断后用同一配置和同一路径重跑，已提交的成功和失败记录都会保留，未提交的尝试重新执行。续跑绑定封存与软件摘要、编译报告、运行环境、Godot 程序、模型及参数、试验组选项。若需更改配置，使用新检查点。检查点含逐题补丁与实验记录，由保管人留在私有目录。正式成绩仍取完整报告。



标注包保留原始关卡、控制改动操作和预算，采样标签与作者的内部改动说明不进入标注材料。若仲裁无法确认计划中的违规样例确实违规，封存会指出题号，由保管人修订后重收。Stage B 单列合规题和违规题意外得到 UNKNOWN 的情况。只有违规全部检出、合规题全部得到明确判定且满足误报率门槛，以及预算边界题符合预期，才通过验收。

Stage A 保留路线语义精确率 `exact_match_rate`，并单列操作约束与完整契约精确率。操作约束覆盖可通关、锁定路径、位置锁和有效编辑预算。未显式标注的编辑预算按实验默认值 3 评分。正式编译仍只接受原始题意、关卡和固定默认值，给定开发集约束不计为模型独立推断。模型连接或响应服务失败会保留题号并单列错误；这类报告不作为正式修复消融的编译时延输入。

正式评测登记请求模型 `LLM_MODEL` 与服务实际返回的模型标识。默认两者相同。若服务使用别名，在 Stage A 的 `run compiler` 和 Stage C 的 `repair_trials` 同时传入 `--expected-response-model '<registered-model-id>'`。每道编译题保留所有回复的模型标识，包括重试时收到的回复。修复的四个模型组逐次核对实际标识。错配、缺失或混用会保留报告并使正式验收失败。纯规则组无需模型。此处核对的是服务报告的模型标识，独立实验记录同时保存提供方和部署版本。


仲裁 JSON 包含 `participant_id`、`corpus_sha256`、`first_label_sha256`、`second_label_sha256` 和 `resolutions`。哈希从工单直接复制。每条裁决的字段与标注模板中的单题结构一致。两份答卷全一致时，`resolutions` 为空对象。

当前产物已做结构核验。候选集无人工标注、仲裁、独立哈希登记或正式盲测成绩。商用工具的同场对照使用另一份 Godot 构建包。

## 误报率的解释

设 15 道阴性对照均无误报。按既定基准口径，样本误报率为 0/15，满足观测值 < 2% 的门槛。在假设样本独立且代表目标分布时，零误报的一侧 95% 精确二项上限为 18.10%。要把此上限压到 2% 以下，至少需要 149 个独立阴性样本且均无误报。来自同一基础地图的多次变更存在关联，适用独立性假设时应核对抽样单位。正式摘要同时报告分子、分母和题库覆盖范围。

## 计费与开发集扩充

Stage A/C 默认以本机 Ollama API 支付费用和云端参考折算分开列出。回环地址实际 API 费用为 0，电费与硬件未计。云端参考使用 SiliconFlow 的 Qwen3-8B USD 0.06/百万输入 token 和 USD 0.06/百万输出 token，按实际返回的 usage 折算。正式报告记录费率来源、币种和日期。可用 `--pricing-json` 覆写 `input_usd_per_million`、`output_usd_per_million`、`source`、`as_of`、`model`。缺失用量时相应估值留空，无模型调用明确为零。[SiliconFlow 费率](https://www.siliconflow.com/models/qwen3-8b)

新版开发集为 12 张地图、36 道题，保留历史 32 道并新增坐标锁、规则锁、实体位置锁及三段断路控制。独立盲测仍为 20 张地图、80 道题。开发集可用 `--capture-responses` 留存模型回复；正式盲测拒绝该选项。锁冲突率仅统计带显式锁的任务，模型组使用格式合规提案，纯规则组使用结构校验后、锁过滤前的候选。最终应用率分母为实际 Godot 审核场景中带锁且已应用的补丁。

## 分发前的重叠检查

将 [保管人预检工具](custodian-preflight-tool.zip) 解压到已核验的评测软件目录。保管人生成私有 `corpus.json` 后，可用以下命令代替直接导出标注材料。开发集摘要从固定的 `evaluation-release.json` 读取。

```powershell
$devPin = (Get-Content evaluation-release.json -Raw | ConvertFrom-Json).dev_manifest_sha256
python -m eval.holdout_preflight --corpus custody/corpus.json --dev-manifest eval/benchmark_v2/dev.json --dev-manifest-sha256 $devPin --reviewer-out reviewer-material --receipt custody/intake.json
```

工具核对基础地图和实际改动后的几何，包括旋转和反射。保管人只在成功生成预检收据后分发标注材料。收据绑定候选题库、开发集和分发文件的摘要，随后仍按原流程保留两份人工答卷、仲裁及独立封存记录。三套本机随机控制各核对 20 张图和 80 道改动题，未生成标注或正式成绩。[本机控制](custodian-preflight-local-control.json)

