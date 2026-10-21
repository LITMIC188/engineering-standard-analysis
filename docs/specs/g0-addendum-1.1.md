# G0 优先交付：#1 → #2 → #22

日期：2026-10-21。状态：用户已选择“1”确认冻结 G0-ADDENDUM-1.1，允许按本轮范围实施。

## 已确认与本次边界

用户已确认：仅实施 GitHub #2、#22；#1 作为已关闭的 V2.4 PR 参考；两票流程级测试切入点；FOUNDATION-1.0 冻结。随后用户指示调整顺序为 #1 → #2 → #22，优先 G0。G0 阶段先完成前置契约；用户再次选择“1”确认本补充后，允许按既定顺序实施。

本文件是 FOUNDATION-1.0 的已确认补充 G0-ADDENDUM-1.1，与 FOUNDATION-1.0 共同构成本轮实施基准。不开启其他 V2.5 票，不宣称解除全部 28 票的共同 G0。

## 1. #1 与基线核查证据

| 检查 | 本次实际证据 |
|---|---|
| GitHub #1 类型与状态 | PR `V2.4: 原文核验、实验审查与 Obsidian 集成`，closed、merged=true |
| #1 合并提交 | `7afa1e120881e2db291e2bf35e9f58c0a4b1ce99` |
| 后续 main 基线 | `a1e6484d951eef7624214912d1e865cf72d692fe`，与 Issue 指定一致 |
| 合并包含关系 | `git merge-base --is-ancestor 7afa1e120881e2db291e2bf35e9f58c0a4b1ce99 HEAD` 退出码 0 |
| 本地副本 | 工作区内 `esa-v25-foundation/`，独立 clone，当前 main，尚未创建开发分支 |
| 工作树 | `git status --porcelain` 无输出，退出码 0 |
| 项目规则 | 克隆仓库中未找到跟踪的 AGENTS.md；遵守用户提供及全局 AGENTS.md 的 Sol/Luna 协作规则 |
| #1 讨论 | PR 讨论、review 与行评聚合结果为空 |
| 执行边界 | 不重新实现或发布 #1；保留 V2.4 严格来源、人审和发布门禁 |

来源：GitHub PR #1 及本地 Git 只读检查。PR 中历史 121 项测试通过为历史记录，本次没有重跑，不将其记成本轮验证结果。

## 2. #2 流程级 API 与数据补充

公开入口保持 `python scripts/job_preflight.py register --request <request.json>`。

请求为一个 JSON 对象；重复键、非有限数值和未知 schema_version 拒绝。版本为字符串 `1.0`。必填字段沿用 FOUNDATION-1.0。job_id 为一个安全目录名，不允许分隔符、路径穿越、绝对路径、Windows 设备名、尾随空格/句点。standard_id、edition 必须为非空字符串。输入必须为存在的 PDF 文件。

策略至少显式列出 job_roots、review_vault_roots、production_roots 三个数组；没有审核库时 review_vault_roots 可为空。允许根与生产根、源文件受保护目录重叠则拒绝。路径比较使用规范化真实位置，拒绝符号链接或 Windows reparse point 路径段；不仅检查最终字符串前缀。输入目录与作业目录分开。调用者策略声明不能证明实际目录性质或业务授权。

产物契约：

| 文件 | 必需信息 |
|---|---|
| manifest.json | schema_version、job_id、input_identity、standard_id、edition、source_pdf、source_sha256、physical_pages（整数或 null）、policy_path、policy_sha256、job_dir、status |
| capabilities.json | schema_version、所需 PDF 计页组件及探测结果、所选计页方法或 null、ocr_executed=false、network_performed=false |
| preflight-report.json | schema_version、status、code、可执行 next_steps、output_files、输入前后哈希是否相同；错误只给安全摘要 |

input_identity 是标准号、版次、源 SHA 的确定性规范化元组哈希；不包含文件路径或 job_id。保持原标准号与版次字符串，不做可能改变身份的语义归一。跨路径身份相同不代表可以覆盖既有作业路径。文件真实物理页数只能来自成功执行的本机 PDF 读取器。

CLI stdout 统一包含 status、code、job_id、output_files、next_steps；退出码固定为 ready=0、blocked=2、rejected=3、conflict=4。不得输出标准正文、秘密环境变量或任意后端 stderr。

### 2.1 状态与重试

| 场景 | 状态/持久化/恢复 |
|---|---|
| 首次登记成功 | ready；三个产物完整保存；仅表示预检就绪，不表示源文审核通过 |
| 缺计页依赖、加密 PDF 无法读取、读取失败 | blocked；目标合法时保存已确认元数据、空页数及报告；报告缺件或修复动作 |
| 输入或策略无效、越界/生产目标 | rejected；不得创建作业目录或产物 |
| 同一 job_id 与同一请求重放 | 返回原完整产物与原状态；不更新计时或修改原报告 |
| 同一 job_id 改输入、版次、源路径或策略签名 | conflict；不覆盖原目录 |
| 缺依赖已补齐后再试 | 新 job_id，保持 input_identity 与旧登记关联；旧 blocked 报告保持不可变。本轮不实现原地恢复引擎 |
| 已有目录缺少产物或产物被改动 | conflict；不推断已经完成，不自动修补或删除 |
| 写入中断 | 不形成可消费的完整登记；保留诊断或未提交目录，新请求不能把其当 ready；人工检查后使用新 job_id |
| 读取期间源 SHA 变化 | blocked；不允许记录 ready 或使用不一致的页数 |

写入顺序需使完整状态最后提交；只有文件齐全且内容一致才可被 #22 消费。并发相同 job_id 最多一个成功提交，其余幂等读取或冲突；不覆盖其他进程产物。

## 3. #22 流程级 API 与完整作业声明

公开入口保持 FOUNDATION-1.0 的 record/report。manifest 必须来自通过内容校验的完整登记且 status=ready；policy 文件与 manifest 中哈希不符、作业目录移出允许范围或源文件已改变均阻断消费。

事件字段沿用 FOUNDATION-1.0，另外显式包含 delivery_endpoint，用于比较交付终点。所有文本身份字段非空；cold_run 必须为 JSON boolean；operation_count 是非负整数且拒绝 boolean。带时区时间统一转换 UTC，end >= start；时区不同但同一时刻不产生重复时间。evidence_kind 为用户声明的证据类别，不等于程序已证明实际审阅发生。

record 写入作业目录内 activities.jsonl，只追加；event_id 在该作业内唯一。相同 ID 相同内容重放不再计数；同 ID 不同内容冲突，损坏日志不得忽略后继续追加。同一 run 的标准、版本、actor、scope、delivery_endpoint、cold_run 和 evidence_kind 不能自相矛盾。

report 请求包含 schema_version、baseline_runs、candidate_runs、output_path。两组均为非空列表，每条 run descriptor 包含 manifest_path、run_id、software_version、scope_id、delivery_endpoint、cold_run、evidence_kind、completed、completion_evidence_ref。完成声明属于输入事实引用，程序只验证其字段、日志绑定与一致性，不自行生成真实完成证据。

一侧重复 run、同一 run 出现在两侧、相同输入存在歧义配对均不能默默重复累计。唯一配对键为（standard_id、edition、source_sha256、scope_id、delivery_endpoint），每侧每个键只允许一个首次完整 run，重复键拒绝，不自行挑选最佳记录；要求两组覆盖完全相同的键集合。比较 run 必须有日志、completed=true、非空 completion_evidence_ref；未完成、缺项或不同口径形成 evidence_issues。

### 3.1 计量规则

- 人工核心 category 为 review、decision、entry、rework；按 actor 合并实际活动半开区间 [start,end)。允许零时长的瞬时操作记录，其人时贡献为0、操作数仍按实际记录计入。相同 actor 跨标准或 run 的重叠也不能重复累加；每标准明细与全体并集可能不相加，必须披露。
- operation_count 始终仅表示实际人工操作，不表示机器任务、重试或包数量。核心操作数仅累加去重后的实际 operation_count，重叠时间不自动减少操作数；输入记录人负责避免将同一次操作录成多个不同 event_id。
- machine_wait、cache_rerun、preparation 分别报告时间和实际人工操作数，不进入首次冷作业核心量；machine_wait 的 operation_count 必须为0，缓存启动或准备中的真实人工操作可登记在对应成本类别。机器执行次数不复用此字段。分类重叠另报告，不将分类小计误认为总人时。
- 对比主口径使用 actual + cold_run=true。test_only 可生成明确标识的模拟计算明细，但总状态不能为真实验收通过；缓存运行不可混入主口径。
- 存在输入/范围问题时主比较为 insufficient_evidence，保留可计算明细；任一指标零基线时仅该指标 insufficient_evidence。缺日志绝不按零量完成处理。
- 两项指标独立返回 baseline_total、candidate_total、reduction、threshold=0.70、threshold_met 和 status；reduction 是比例而非百分数字。降幅允许为负数。数据不充分时 reduction=null、threshold_met=null。
- 多标准先聚合原始量再计算；报告每标准明细与执行顺序、冷/缓存、准备成本、记录来源局限。程序不会据此自动认定专业审核、知识批准或产品合格。

### 3.2 报告和恢复

report 顶层至少有 schema_version、status、evidence_kind、metrics、baseline、candidate、per_standard、overlap_disclosure、excluded_costs、evidence_issues、limitations。

record 状态 recorded/duplicate 退出码 0，输入不合法退出码 3、冲突退出码 4。report 计算完成且证据字段充分退出码 0，证据不足退出码 2；达到 70% 与否以指标字段表示，不把未达标混为程序崩溃。模拟报告必须有显式标识，不能返回 actual 验收通过。

事件日志和报告只写 #2 策略允许的作业目录。报告内容相同的重复生成幂等，不同内容同目标冲突；新增证据后以新报告名重算，保留旧报告。损坏日志或中断行阻断读写，不截断历史。所有恢复均不修改原人工记录。

## 4. 抽样与质量恢复在本轮的适用性

本轮不实现 #11 的抽样、#12/#13 的质量暂停恢复；登记与计量不得绕过后续门禁。为避免 G0 的已确认规则丢失，完整保留以下约束：

- 按标准版次和处理阶段分别抽样：源文按物理页、译文按块；N=0 取0，其他 n=min(N,max(10,ceil(0.05*N)))。
- 固定总体、规则和种子可复现；覆盖增补披露；已知异常、安全关键、工程解释等必审项不因抽样获豁免。
- 数字、单位、义务、否定、条件、例外、来源等实质错误暂停同一标准版本同一阶段及依赖下游；独立标准不连带暂停。
- 恢复前同类问题全量自动重检，受影响项全部人审，范围不明整批人审；缺复核、过期结论、新实质错误均不得恢复。恢复生成新状态并重算下游，原错误历史保留。

这些为后续契约边界引用，不是本轮功能完成声明。

## 5. 测试与验证证据计划

两组 seam 已由用户分别确认。按一个行为红→绿循环：

1. #2：合成 PDF 经 CLI 形成完整登记；再逐项覆盖重复/冲突、页数、身份、源不变、越界/生产/重解析路径、缺依赖及不完整产物。
2. #22：受控活动经 CLI 形成报告；再逐项覆盖记录身份、幂等/冲突、区间并集、操作计数、成本分类、完成声明、缺日志、零基线、范围/冷运行/证据类型混用。
3. 保留 V2.4 回归、Schema 校验、CI 演示及打包干净解包验证；实现后才生成实际命令、退出码和结果。

实际现状：系统 Python 3.14.7；PATH 上 pdfinfo 已发现，尚未以 PDF 调用验证；系统 Python 未发现 pypdf/reportlab/jsonschema/yaml/mypy，PATH 未发现 pyright/mypy。已定位应用自带 Python 依赖目录，仍需实现阶段核实可用组件。缺类型工具时不能以 compileall 冒充类型检查。此为开发验证待办，不是 G0 契约缺口。

## 6. G0 核查结论与不确定性

| G0 项 | 结论 |
|---|---|
| 范围、顺序、基线、规则 | 已明确；本轮 G0 优先，后续 #1 核查 → #2 → #22 |
| 测试切入点 | 两票已获用户确认 |
| 原冻结 Spec | FOUNDATION-1.0 已确认，不撤销 |
| 数据/状态、恢复与计量细化 | 本补充已写明，已获用户确认 |
| 抽样/质量恢复 | 规则保留，本轮无实现范围，不宣称后续票完成 |
| Q1–Q17 原始编号追踪 | Issue 记载已确认，但当前材料未找到逐题原文；不编造逐题映射，仅按可读 Issue 与已确认 Spec 追溯。本轮未要求新决定该17项 |
| 真实输入/审核库/人时证据 | 后续真实验收前置，本轮合成开发不假设已具备 |
| GitHub blocked 标签 | 保持原样；本地确认不自动修改远端状态 |

G0-ADDENDUM-1.1 已获用户确认，仅对 #2、#22 本轮实施解除契约前置；其他票和真实环境门禁继续保留。
