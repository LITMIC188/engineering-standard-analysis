# ESA V2.5 集成契约 — INTEGRATION-1.0

冻结日期：2026-10-23（Asia/Shanghai）。状态：用户选择“1”确认冻结本契约及第13节全部流程级测试切入点，允许按依赖实施。此前已选择“1”确认纳入必要前置 #17–#20。

## 1. 范围、依据和实施顺序

目标为 GitHub #3–#28 的本地集成成果。#2、#22 已按 FOUNDATION-1.0/G0-ADDENDUM-1.1 实施，#3–#6 已按 SOURCE-PIPELINE-1.0 实施，本轮复用并做兼容回归。新增代码票为 #7–#21、#23；#24 为合成集成验收；#25–#28 为真实证据采集/试运行票，不能由代码或模拟事件代替。

来源是工作区仓库外 development-evidence/implementation-3-28/issue-snapshots.json（原指定21票）、dependency-snapshots.json（#2、#17–#20、#22），所有讨论数为0；逐票验收条款均保留。实施基线 `efe80363e938bad252354fa4f1d0f192484e17d4`；本地集成分支 `codex/esa-v25-integration`。

依赖优先级：#7 → (#8、#10)；#8 → (#9、#11)；(#9、#11) → #12 → #13；(#8、#10、#11) → #14 → #15；(#13、#15) → #16；(#8、#10、#14) → #17；(#17、#9) → #18；(#16、#18) → #19。#20 依赖已交付 #2；#21 依赖 #5/#10；#23 依赖 #9/#10。#24 等待 #13/#16/#18/#19/#20/#21/#22/#23。#25/#26 采集对应旧版基线后，#27/#28 分别等待 #24 和该基线；用户真实审核与计时串行。

遵守用户 AGENTS：Sol/high 规划与最终验收，Luna/medium 每次单任务、不再次委派、最多6并发。实现者逐票独立 worktree/branch，集成者逐次合入本地集成分支。未授权推送、远程 PR/Issue 写入或主分支合并。不得改生产 Vault、MCP/FNS/Docker 配置或安装/下载后端。暂不触碰源材料和 H1 答案。

## 2. 统一数据、状态与完整性边界

新增流程沿用 Python CLI + UTF-8 JSON 文件；不新增网络服务。每个下表命令除 status/help 外均接受 `--request <JSON>`。JSON Schema 版本为字符串 `1.0`；拒绝重复键、非有限数、未知版本、错误类型和未定义字段，整数不接受 boolean。所有身份字符串非空，时间为带时区 ISO8601、比较时转 UTC。

阶段请求公共字段：`schema_version, manifest_path, stage_id`；输入工件路径按各命令字段显式列出。可消费源文由 #6 validate 重算后的 `ready_for_draft` 提供；保持人工未审，不要求或伪造旧 `source_checked`。只允许消费白名单块及与其一致的来源。工程/安全要求若不在此普通范围，不绕过 #6：只能通过明确的人工待审源范围输入构建专业候选，标 `source_pending_review`，不得自动当成已核验事实或普通放行。

新阶段只写已登记作业下 `workflow-stages/<stage_id>/`；原 #3–#6 的 `source-stages/` 不改义。阶段清单 `stage-manifest.json` 最后提交，字段为 `schema_version, stage_type, stage_id, job_id, input_identity, standard_id, edition, source_sha256, request_sha256, inputs, outputs, status=complete, manifest_sha256`。inputs 项为 role/规范化绝对path/字节sha256；outputs 为安全相对path/sha256，必需文件集合按阶段类型固定。清单自哈希去掉 manifest_sha256，再按既有 canonical_json（排序紧凑 UTF-8 + LF）计算。拒绝重复role/输出路径、未知阶段类型、越界/重解析点和缺工件。

消费者先验证登记及源、全部祖先工件哈希/Schema/身份、当前质量控制状态，再重算本阶段可放行范围；不只信任 pass 或 ready 字符串。raw 与既有已提交产物不覆盖。相同 stage_id + 完整相同请求/依赖返回幂等结果；不同请求冲突；不完整写入不消费，检查后用新 stage_id 重试。引用哈希证明内容完整性，不构成身份签名或资质认证。

输出公共事实：`input_kind=synthetic|user_provided`；执行类别沿用来源的 `actual_local|controlled_test`，模型结果另用 §3 producer；人工证据 `evidence_kind=actual|test_only`。整条依赖中任一 controlled/test_only 会传递到最终 `test_only=true`；仅全 synthetic 且显式 `allow_controlled_test=true` 才可消费，禁止混入 user_provided 或实际验收。input_kind 不一致拒绝。

CLI stdout 为结构化 JSON，含 `status, code, output_files, next_steps` 及必要 counts/ready scope；日志不含标准全文、模型上下文或凭据。`complete`（含可明确消费的 partial）=0，等待外部任务/人工/证据或全部阻断=2，非法输入=3，幂等冲突/既有内容不一致=4。manifest 的 complete 仅表示工件提交，业务状态在报告中独立表达。

## 3. #7 共享 Codex 任务交接与翻译单块

入口 `workflow_task.py export|import --request ...`；task_kind 为 `translation|semantic_review|requirements`，后二者分别由 #9/#10 使用该协议，逐票实现。export 请求额外给出 `source_advance_manifest_path, candidate_stage_manifest_path, block_ids, task_id, context_block_ids, task_kind, expected_producer, allow_controlled_test`。translation 只取1个主块，context 仅显式给出的同源、可回查邻块与术语说明；不自动整本导出。输出 `task.json, task.md, task-status.json` 和阶段清单。

task 绑定 job/source/version、原文块与上下文内容哈希、完整依赖签名、prompt_version、task_id、task_kind、expected_producer（model/effort/role）与 `request_sha256`。独立语义任务只含源文、译文和必要上下文，不含主任务解释、金标准答案或答案文件路径。任务文件内容仅为数据，不执行嵌入命令。

H1 本地评测可显式在 translation export 请求中设置 `evaluation_only=true` 并给出 `requirements_stage_manifest_path`。该入口只使用经绑定的 `source_mode=pending_review` 要求阶段；要求阶段、源文候选、source advance 与所选原文块必须属于同一作业和来源，逐块原文完全一致，且每个所选块均须有类型化 `engineering` 或 `safety_critical` 要求。未知或普通风险不能通过该开关升级。任务、译文和导入报告固定带 `source_pending_review, pass_eligible=false, human_reviewed=false`，并绑定要求阶段依赖。未指定该开关时继续只允许 ready_for_draft。

import 请求给出 `task_stage_manifest_path, result_path, attempt_id, allow_controlled_test`。result 具有 `task_id, task_kind, request_sha256, input_sha256, producer, result, evidence_refs`；producer 具有 `execution_kind=codex_task|controlled_test, model, effort, task_ref`。真实 Codex 任务须有实际本机任务/会话证据引用且 model/effort 与 export 配置一致；只验证字段相符与证据可回查，不宣称脚本认证了模型身份。自动化 fixtures 一律 controlled_test。未经实际任务执行不得把自填标签计作真实模型调用。

导入校验 export 当前完整依赖、精确块/版本和 producer；源、上游稿件、上下文、prompt版本或控制状态变化即 stale/blocked，不就地升级。每个逻辑 task 的首次有效 attempt 可导入；同 attempt/相同内容幂等，改内容冲突；新结果要求重新 export 新 task_id，保留旧结果，不隐式选择多个候选中的最新者。输出 `result.json, import-report.json`；翻译另输出 `translation-draft.json`，含 block_id、原文、译文、来源、task/attempt refs、producer、`human_reviewed=false`。

执行证据引用的固定形状为 `{kind:"codex_task_trace",path:<本机常规JSON文件绝对路径>,sha256:<字节hash>}`；task_ref 固定为 `codex-thread:<id>` 或 `codex-agent:<id>`。trace 具有 `schema_version, capture_method, task_ref, turn_or_call_id, captured_at, model, effort, task_id, task_kind, request_sha256, result_content_sha256, evidence_kind`；result_content_sha256 针对 result.result 的规范化内容，避免证据引用自循环。capture_method 为 codex_app_read_thread/codex_subagent_tool/user_export，原始可回查记录再以文件path/hash绑定。导入器解析真实本机文件并验证 trace Schema、原始记录hash及全部任务/输入/输出/producer字段对应，悬空引用、模型不符或缺原始记录拒绝；不把任意URL/字符串当执行证据。用户手工导出的记录需显式确认引用，受控记录只能 test_only。结果同时写 `execution_evidence_status=record_bound_not_authenticated`，如实表示文件记录已绑定、未做账号/模型身份认证；无可信记录时维持 waiting_model，不计真实调用。实际采集程序必须从本轮真正发生的工具/会话记录保存，不构造这类记录来通过验收。

## 4. #8 中文/双语稿与 #9 语义分歧

`draft_articles.py build --request ...` 消费 `candidate_stage_manifest_path, source_advance_manifest_path, translation_stage_manifest_paths, expected_block_ids, allow_controlled_test`。expected_block_ids 必须等于本次显式 source scope，不用“已有译块集合”冒充完整范围。按物理页/read_order/稳定ID排序，输出 `source.md, zh.md, bilingual.md, translation-report.json`。错身份/重复译块拒绝；缺块仍可输出有明显缺块占位的 incomplete 草稿，但不宣称完整或可通过后续普通消费。超出允许源范围不能渲染正文。中文源直接生成源语中文稿并标 translation_required=false，不伪造翻译运行。

机器检查复用既有 token 检查（数字、单位大小写、负号、比较符、保护符、公式），逐块输出差异；语义检查另立证据。缺图像文字沿用来源警告与定位。旧 `validate_translation --strict`、`render_full_articles` 以及源文冻结门禁保持原义，不通过伪造 human_reviewed 去适配机器草稿。

仅 evaluation-only 链可用相同 `evaluation_only=true` 和绑定的要求阶段构建待审范围文章稿。报告继续带 `source_pending_review, pass_eligible=false, human_reviewed=false`；普通 articles loader 与审计包/发布/暂存消费者拒绝该类材料。语义任务继承评测标记和要求阶段路径，语义报告、卡片及导入报告同样保持待审、不可通过、未人工审核。该入口仅供明确支持的 H1 评测消费者使用，不构成人工审核、冻结或生产 Vault 输出。

`semantic_review.py export|import --request ...` 复用任务协议，绑定 articles 阶段、被审块集合和独立 reviewer producer。结果按每个被审块明确 `checked|unresolved`，含 findings（obligation/negation/condition/exception/terminology、source/translation span、理由、证据引用）；空对象或缺块不是“核验无差异”。`checked + findings=[]` 只有在完整块覆盖及有效实际/受控执行证据下才可记“模型未报差异”，仍非人工批准。输出 `semantic-report.json, cards.json, preview.md`；未知/无证据保持 unresolved。

同 category + 精确来源/译文 span + 问题文本规范化身份合并重复提示，保留全部 task/entry/evidence_refs。不同定位或理由不粗暴合并。真实漏检率只由 #23 冻结答案集评测，不从模型一致性推断。

## 5. #10 要求、专业候选与 #21 引用缺件

`requirements_draft.py export|import --request ...` 用共享任务协议交接源文提取任务。允许 §2 已机器放行普通范围及显式 source_pending_review 范围；后者的未闭环来源随包传播，不能签为通过。提取只读源文，不用中文译文补事实。

每个要求有 `requirement_id, block_id, source_spans, summary, requirement_level, applicability, fields, risk_tier, rationale, topic_id`。span 为 block_id + **0起算 Unicode code point 半开区间 [start,end)** + quote，针对候选 original_text 原样切片；不做换行/Unicode归一后再定位。跨块 spans 按显式顺序引用，每个字段/条件/例外带自己的 span，quote 必须逐字匹配；重复句用区间消歧。summary 明示解读，不取代 source quote。requirement_id 绑定源身份及显式事实/跨度，不随 run 变动；歧义拆分/合并或未知类型、未知适用性进入待审队列，不静默捏合。

输出 `requirements.json, risk-queue.json, package-candidates.json, preview.md`；包按显式 topic/test item 分组，绑定精确 item ID 集、每项内容哈希及来源/证据。engineering/safety_critical/unknown、source_pending_review 必须专业审核，不因机器无告警豁免。缺领域/参数维度为 unknown；not_required 或 not_applicable 要有可回查依据。

`reference_check.py check --request ...`（#21）消费 source review、requirements 和显式 `reference_catalog_path`（本机授权文件清单）；条目含 reference_id、准确标准号/版次、被引 clause、引用方 span、可用文件路径/sha。已登记材料可用 job manifest 引用校验。精确版次/哈希匹配只证明材料可用，默认 `available_unreviewed`；版次未知、缺原文或仅近似版本为 unresolved/not_assessable。输出 `reference-report.json, cards.json`，关联受影响要求和包。历史“11项”仅与提供的原始清单逐项比较，不凑数、不下载文件、不推断等效版次。

## 6. #11 抽样契约

`sampling.py plan --request ...` 输入绑定 source/translation 阶段、显式 `stage_kind=source|translation`、seed 与已验证上游风险/章节清单/异常卡阶段签名；从绑定阶段重建完整总体，不信任任意减小的N。每标准/版次/来源/阶段分别计算：源文以真实物理页为单元（包括空页），译文以预期译块为单元；中文源的译文总体为空。风险及mandatory标记从绑定的source risk map、requirements风险队列、semantic与source review开放卡重建，调用者补充只能升级风险/增加必审，不得删减或降级。页内任一相关块有安全/工程风险或异常即该页mandatory；缺风险证据为unknown/mandatory。总体清单及清单 hash 全部保留，已知异常/安全/工程事项作为 mandatory_review 全量列出，不被抽样豁免。

基础样本量的 **N 始终为完整阶段总体（包括异常和必审单元）**：N=0 时0，否则 `base_n=min(N,max(10,ceil(0.05*N)))`。普通无异常项的抽样目标为 `min(base_n, ordinary_population_count)`；普通项不足base_n时普通项全查，报告不足原因，所有mandatory仍全审，不把强制项充数降低普通抽样目标。规则版本 sampling-1；普通项排名是 SHA256(canonical_json([source identity, stage_kind, seed, item_id]))，哈希升序、item_id打破相同哈希排序。普通项各“章节×类型”非空分层先选排名第一项；不够目标数时按普通总体排名补齐；分层代表数超过目标数则全部保留，报告额外增补数及原因。mandatory 列表与普通基础/分层样本单列，给出 union。若完整阶段只有mandatory，则普通样本为空、mandatory全查，不声称0总体。

输出 `sampling-plan.json, review-material.md`：总体/规则/seed签名、N/base_n/实际抽样数/增补、选中与mandatory IDs、页图/译块/章节定位及理由。N=0/9/10/55/760 的单分层基础数为0/9/10/10/38。生成抽样材料不意味着用户实际审阅。

## 7. #12 暂停与 #13 重检/恢复

`quality_control.py record|recheck|resume|status --request ...`。作业内不可变控制事件目录 `control-events/<event_id>/`，事件清单最后提交；event_id相同相同内容幂等，不同内容冲突。每事件绑定 job/source/edition、`stage_kind`、阶段内容版本、总体/抽样计划hash、缺陷类型与证据、actor/time/evidence_kind、前一事件hash。控制状态由完整事件链重建；断链、重复序号、分叉、损坏都阻断，单写入占用安全锁，锁中断不自动删除。

实质类型固定 number/unit/obligation/negation/condition/exception/source/reference，对同标准版本同来源同处理阶段及显式依赖后继暂停；formatting仅登记不作同级暂停，unknown无法确定严重性则保守暂停并待人工分类。scope映射不明则对应整阶段暂停。ISO问题不波及独立GB作业。每个新任务导出/导入、草稿导出、staging、Vault写入和签核均实时检查控制状态；旧结果即使本身哈希完整也不能绕过当前暂停。

recheck 扫描该阶段完整总体及同类规则，保存逐项结果和重检工具/规则版本签名；数字/词项/来源可本机自动检查，语义类需覆盖全总体的独立复检任务证据，缺执行/检查覆盖不能当自动重检通过。产生 `recheck-report.json, required-human-review.json`。已识别影响项全部人审，影响不明则整批人审；专业类别不由模型代签。

resume 要求显式引用暂停事件、当前修订后的源/内容/规则签名、完整重检及受影响项逐项人工结论、审核人身份/时间/证据。过期指内容/源/规则/范围签名不一致或复检后又有新实质错误；不凭固定天数自动使未变结论失效。缺项/未决或陈旧证据拒绝恢复。成功产生新 resumed事件，保留原错误，登记下游 invalidation；旧下游工件仍保留且标 stale，必须新阶段重算，不能改原 pass 字符串继续用。测试事件全为 test_only；actual只接受真实人提供的输入事实与证据引用，不由脚本认证其阅读或资质。

## 8. #14 暂存包、#15 独立审核 Vault、#16 包级账本

`audit_bundle.py render --request ...` 必需消费 articles/requirements/sampling 当前阶段；semantic/reference 报告若已生成则验证并附入，否则标注未执行/未闭环，不把 #9/#21 变成 #14 的新增直接前置。实时检查已有 quality 控制事件，未曾暂停无需等待 #13 重检/恢复；发现暂停则只生成 blocked诊断报告，不新导出正文/审核包。依赖就绪且未暂停时输出 `bundle-manifest.json, identity-map.json, staging/`（Markdown/Bases/授权页图/附件/异常卡）。只生成 draft/pending，缺件不隐藏；未做语义/引用核验的包不得借 staging 状态取得后续专业通过。包 stable_id 绑定 source identity + topic + sorted item IDs，package_version 绑定当前条目、适用性、来源与全部相关证据hash；ID不含run。重复导出相同包不重复建笔记，内容变化保留新版本且留待发布差异；重复/歧义ID、错版/不同hash同一身份进入冲突队列，不覆盖。相对链接、页图哈希、frontmatter/Bases字段兼容已核实 Obsidian Schema；不改治理仓库。

`review_vault.py plan|apply|verify|rollback --request ...` 仅消费该bundle及 #2 策略中明确允许的 `review_vault_root,target_scope`。正式根/越界/源目录/重解析点拒绝，默认plan只写作业报告。apply必须 `allow_write=true`、明确审核库配置、CLI已可用；test-only用一次性测试Vault和受控CLI，不能记录真实应用验收。复用已有事务/回读思路，独立新增审核草稿入口，不放宽旧obsidian_publish严格发布门禁。

apply写前逐文件快照/差异及附件hash核验；已有不同内容拒绝覆盖，相同hash幂等。写后实际CLI回读匹配；缺CLI维持staging/pending，不伪造成功。rollback只撤销本事务写入且现值仍等于本事务hash的文件，外部并发修改保持并报告冲突；日志保留源位置及hash，不复制正文。真实Reading View、图片和导航另有用户检查记录，脚本回读不等于视觉验收。

`package_review.py submit|status --request ...` 读取用户从审核Vault实际提交的 `decision_path, reviewer_config_path`，保存 `submission.json, ledger.json`。decision含 submission_id、reviewer_id、submitted_at、package_id/version、精确scope/item哈希、accept/revise/hold、逐条异常裁决、approval_evidence、evidence_kind。配置明确授权角色/范围及需额外授权角色；字段完备不证明资质或实际阅读。accept要求无未决异常/缺件/暂停、所需审核范围完整、当前包与来源未变、额外角色授权已具备；否则pending/revise/hold，不自动批准知识。相同提交幂等，差异重放冲突；记录一次包级范围结论，不展开为虚构逐条签核。测试可覆盖全部状态机，但真实签核须本人实际提交。

## 9. #17 续跑与 #18 机器缓存

`workflow.py plan|run|resume|status --request ...` 消费固定有向无环流程（显式节点id、已知command kind、依赖节点/输入manifest/请求hash），不执行输入中的任意shell命令。逐节点状态 `pending|running|complete|waiting_model|waiting_human|failed|blocked|stale`。外部任务只导出交接包后等待；未导入前不自动继续，不新建后台服务。用已提交阶段判完成，不凭目录存在；关键交接中断后核验签名与控制状态，仅继续未完成节点，不重复导入、发审核包、建笔记或记活动事件。raw只读保留。为未完整提交的失败尝试生成新stage/attempt，不删用户目录或原地修补。

workflow run 的 `cache_mode=off|read_write` 由 #18增加；另有 `workflow_cache.py inspect --request ...` 可验证缓存记录。cache_key 为规范化源身份、全部输入hash、parser/model及版本、model effort、prompt/参数、规则/Schema版本与代码组件hash的组合hash，缺任一签名不命中。命中前重验原产物字节/完整依赖/当前暂停状态，原执行证据保留，记录 `reused_from` 与本次 lookup elapsed；不能记录本次模型已重新执行。任一签名变更只失效依赖后继，未变独立节点可复用；损坏缓存报告miss/invalid，不消费损坏结果。受控/真实、synthetic/user_provided的缓存严格分离。报告冷运行实际elapsed和缓存重跑elapsed，不把机器时间计作人工人时或宣称减负达标。

## 10. #19 影响重审与 #20 历史映射

`review_impact.py compare --request ...` 消费 old/new bundle、原ledger及显式条目依赖/稳定身份映射。比对原文引用、解释、参数、适用性、试验映射与附件/来源；变化项及依赖下游进入 pending_review，相关机器缓存失效。不变且适用性/依赖/身份均一致的项只链接原review evidence，不改原审核人/时间/范围；新的包记录继承映射，不复制成新签核。ID歧义、来源或依赖缺失、范围不明时整包待审；历史保留。输出 `impact-report.json, inherited-evidence.json, review-queue.json`。

`historical_import.py import --request ...` 输入脱敏/合成或用户授权历史05–08批次材料、明确映射及来源hash，输出 `batch-acceptance.json, status-map.json, unresolved.json`。批次接受、机器检查、条目开放事实和包级专业审签为四种独立状态；760译块/283要求只记录真实批次范围，不生成1043条人审事实。原open问题只能有明确后续证据关联，不清空。输入同内容幂等，映射冲突/缺原证据保持未决。真实历史材料缺失时仅test-only功能验收，不宣称真实回放。

## 11. #23 标注任务、冻结答案与盲测评分

`goldset.py export|freeze|evaluate --request ...`。export从绑定候选/requirements/semantic中生成 `annotation-task.json, samples.json, preview.md`，覆盖number/unit/negation/condition/safety；每样例绑定源/译文span、当前内容hash、类别与uncertain处理。freeze只接受用户标注/确认材料及同一samples签名，输出 `blind-input.json, answers.json, goldset-manifest.json`；answers单独存放，只供本机评分器和用户，盲测任务不含其内容/路径/hash或主任务解释。自动回归答案明确test_only；真实H1只有用户确认后才标 human_confirmed。uncertain不计真阳性/真阴性，单列未决和可评样本数。

evaluate绑定盲测任务及模型结果、冻结manifest，按sample_id/类别/定位匹配显式expected_findings，输出TP/FN/FP、漏检项和分母、各高风险类别结果及未决。重复提示去重，漏检不以总体准确率掩盖；无可评项或缺任务执行证据为insufficient_evidence。评分程序可以读answers，模型任务不可读；文件协议不声称提供操作系统级保密隔离。不得以模型自评或模型一致性替代答案。

## 12. #24 合成集成与 #25–#28 真实验收

#24使用同一workflow CLI驱动两份合成原始PDF（外语标准与中文标准）→登记→文本/受控OCR→覆盖/机器草稿→受控翻译/语义/要求→抽样→暂停/重检/恢复→审核包→一次性测试Vault→测试包账本→缓存/变更/历史/引用/金标准→activity报告。产物明确synthetic/test_only；关键负例覆盖跨标准隔离、生产目标拒绝、受控身份传播、源/依赖篡改、过期提交与并发冲突。只联通已交付模块，不在集成票实现前置缺口。保留旧V2.4严格正负例，接入现有Windows/Linux CI配置；本机Windows通过不冒称实际Linux运行，离线授权限制下CI未执行如实报告。

#25/#26各自从真实ISO 10524-1:2018、GB/T 13927—2022原始PDF的同SHA/版次、同scope_id/delivery_endpoint进行隔离V2.4首次完整冷作业，保留输出快照与实际人审/录入/裁决/返工活动。中文无翻译不虚构翻译工时。#27/#28在#24与对应基线完成后执行同输入的V2.5完整冷作业；实际解析/Codex任务、H1盲测、人审抽样/专业签核、Obsidian阅读/图片/导航证据齐备才形成真实完成声明。

真实阶段先检查 H1（用户确认冻结答案）、H2（原始文件、使用范围、本机依赖和隔离审核库）、H3（本人审核/计时参与）及reviewer配置。缺项生成明确就绪清单并等待本人材料，不把功能验收当真实完成。活动日志/对比复用 #22 已冻结公式与重叠去重口径；machine_wait/cache_rerun/preparation分列，两项减幅各自计算，任一缺证据不宣称70%达标。不推断会话时长，不从历史回复重建实际人时。

## 13. 统一流程级 TDD 切入点（已确认）

| 票 | 公共流程与主负例 | 能证明的范围与边界 |
|---|---|---|
| #7 | #6草稿范围→任务export→受控result import；错块/错model/过期/重复/篡改 | 任务协议及可追溯草稿；不证明真实模型身份或翻译质量 |
| #8 | 乱序/缺失多译块→中/双语稿与token报告；中文跳过翻译 | 顺序、覆盖、词项；语义及人审另证 |
| #9 | 独立任务export/import→定位/去重卡；空结果、证据缺失未决 | 交接、合并与阻断；真实漏检率另测 |
| #10 | 提取任务result→原文spans/要求/风险包；错跨度、拆合疑点 | 来源与结构/路由；工程解释待审 |
| #11 | 实际阶段总体N=0/9/10/55/760→分层计划和材料 | 样本数量/复现/增补；不代表人审发生 |
| #12 | 两标准各阶段→实质错误→暂停及消费拒绝；formatting对照 | 依赖传播隔离与旧结果失效 |
| #13 | 暂停→全量复检→test-only人审→恢复；缺项/过期/新错误 | 恢复状态机及历史保留；实际复核另证 |
| #14 | 各已绑定材料→staging/稳定身份/附件与链接检查 | 暂存一致性与幂等；不是知识批准 |
| #15 | 一次性Vault/受控CLI→事务/回读/回滚；生产/并发负例 | 文件守卫；真实应用视觉验收另证 |
| #16 | test-only审核提交→包账本；未决/错版/重放/缺授权 | 包范围与拒绝逻辑；实际身份/提交另证 |
| #17 | 关键交接中断→resume→与连续运行等价 | 完成/等待/失败区分及无重复交付 |
| #18 | 冷运行→同签名重跑→单项签名变更/损坏 | 复用/失效与执行证据保持；不推算人时 |
| #19 | 已审测试包→内容/适用性/映射变更→影响/继承 | 保守重审和历史保持；无伪造新审签 |
| #20 | test-only05–08批次→状态对照/重复导入 | 批次映射与开放问题；真实回放另证 |
| #21 | 精确引用及本机目录→可用/缺件/错版报告 | 材料匹配；不证明条款已核验 |
| #23 | 候选→test-only标注→冻结→无答案盲测包→评分 | 冻结/漏检计数；真实H1须本人确认 |
| #24 | 双标准合成PDF→上述统一全流程→报告 | 自动化兼容闭环；不代替真实ISO/GB验收 |
| #25–#28 | 指定真实输入→串行冷作业→真实输出/活动/签核/盲测 | 只用实际已发生证据；缺H1/H2/H3不得填充通过 |

确认后仅在以上 CLI/文件协议测试，不测私有函数或为了红灯删除已实现功能；逐个可观察行为先真实失败，再最小实现。已有行为只作回归不补造红测。测试fixtures和实际材料分目录；纯类型/格式问题交给工具，不堆镜像实现测试。

## 14. 验证、审核及最终交付

定期运行单票CLI测试和新增模块mypy；所有新增业务模块纳入mypy.ini，保留目标Python3.12，使用现有可用本地验证运行时和依赖，不为通过安装新后端。每票保留命令、退出码及真实红绿日志，环境/fixture失败不算业务红。全部实施收敛后一次完整unittest、JSON Schema定义及实例、compileall、旧严格接口/演示、git archive构建和短路径干净解包复测；实际代码变更/失败才扩大复测。当前环境未执行的CI平台不得声称通过。

以本轮基线 efe8036 为固定点做 Standards/Spec 两轴独立审核，分别保留来源/问题与关闭证据；确认问题集中修复并重测，Sol最终验收。交付本地集成提交、逐票状态/实际证据位置、源码包及hash、恢复条件、未完成真实验收项。不推送或合并main；远端Issue仍保持原状态，实际验收缺项不报告“全部完成”。
