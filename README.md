# engineering-standard-analysis

V2.4 本地开发版：原文核验、源语/中文/双语全文、实验方案差距审查与 Obsidian 文件发布适配。

入口是 [SKILL.md](SKILL.md)，使用 `$engineering-standard-analysis`。以冻结源语原文为事实来源；外文解析与专业中文翻译可从同一底稿条件并行，中文原文跳译。自动结果保持草案，真实来源审核和工程审签分别记录，不自动认定产品合格或认证。

## 使用与安装

将完整目录放入一个 Codex Skill 根目录，保留已有同名目录，避免重复安装。当前修改目标是工作区目录，没有自动安装到用户全局 Skills，也没有修改第三方 Skills。

```powershell
python -X utf8 scripts/doctor.py --check-cli
python -X utf8 scripts/esa.py --help
python -X utf8 scripts/demo.py --out run/<new-demo> --format md
python -X utf8 -m unittest discover -s tests -v
```

Python 标准库支持文本/CSV/DOCX/XLSX和自有 JSON 格式发布文件。数字PDF使用已有 `pypdf` 或 `pdftotext`；PDF演示需 `reportlab`。完整 JSON Schema 校验需本地 `jsonschema`；外来非JSON YAML可用本地 PyYAML。运行脚本不会自动安装组件、下载 OCR 模型或联网翻译。

## 运行说明

- [本地运行与证据契约](references/runtime-contract.md)：旧入口、原子引用、多段方案来源、审查组、引用闭环、版本映射及显式迁移。
- [登记 PDF 文本候选](references/source-candidates.md)：V2.5 #3 的 JSON CLI、阶段清单、来源定位、哈希校验及草案状态。
- [登记扫描 PDF OCR 候选](references/source-ocr.md)：V2.5 #4 的本机 RapidOCR / 受控测试协议、页图证据、失败定位和阶段哈希。
- [审查源文覆盖与候选差异](references/source-review.md)：V2.5 #5 的六域清单、页/块定位、差异卡片、风险路由和只读重算入口。
- [自动放行普通源文至草稿](references/source-advance.md)：V2.5 #6 的机器快照、普通块草稿范围与后续消费重验。
- [单块翻译任务交接](references/workflow-task.md)：V2.5 #7 的任务导出、执行记录绑定、结果导入和当前来源重验；产物保持草稿及人工未审。
- [中文与双语草稿](references/draft-articles.md)：V2.5 #8 的源文顺序、译块覆盖、缺块占位和机器词项检查。
- [独立语义复核任务](references/semantic-review.md)：V2.5 #9 的逐块检查、定位卡和执行记录；模型未报差异仍不代表人工批准。
- [要求提取草稿](references/requirements-draft.md)：V2.5 #10 的原文跨度、专业待审队列和包候选；机器提取不代替专业审核。
- [分层抽样材料](references/sampling.md)：V2.5 #11 的完整总体、普通样本和全量必审项；生成材料不表示实际审阅。
- [质量暂停与恢复](references/quality-recovery.md)：V2.5 #12/#13 的阶段门禁、全量复检、独立模型任务和逐项人工复核；旧结论过期后需重新复检。
- [审核包暂存](references/audit-bundle.md)：V2.5 #14 的稳定包身份、来源定位、草稿与开放问题；暂停时只生成阻断诊断。
- [流程计划与续跑](references/workflow.md)：V2.5 #17 的固定命令图、模型等待、工件重验及中断恢复。
- [机器步骤缓存](references/workflow-cache.md)：V2.5 #18 的完整签名、原产物复用和只读检查；复用不计作新模型执行或人工减负证据。
- [审核 Vault 发布](references/review-vault.md)：V2.5 #15 的隔离审核库 plan/apply/verify/rollback、事务所有权与 CLI 回读边界。
- [包级审核账本](references/package-review.md)：V2.5 #16 的精确范围、授权角色、当前证据重验和不可变历史；测试事件不作为真实专业审签。
- [更新后的影响重审](references/review-impact.md)：V2.5 #19 的变更与依赖范围、原证据引用及整包待审；不生成新签核，也不声称清理全局缓存。
- [引用材料缺件检查](references/reference-check.md)：V2.5 #21 的精确版次与文件匹配、缺件卡及历史清单对照；材料可用仍待核验。
- [金标准标注与盲测](references/goldset.md)：V2.5 #23 的候选、冻结答案与逐类漏检评分；真实答案确认和模型执行另需实际证据。
- [历史批次状态映射](references/historical-import.md)：V2.5 #20 的批次接受、机器验证、开放问题与专业审签分离，不将聚合计数扩写为逐条人审。
- [作业登记与预检接口](references/job-preflight.md)：V2.5 独立 CLI、路径策略、登记状态、输出哈希及下游清单校验入口。
- [活动记录与减负报告](references/activity.md)：人工区间、操作计数、独立成本和证据充分性规则。
- [原文流水线](references/source-pipeline.md)：OCR候选、几何布局、标题注册、完整性清单、冻结及全文交付。
- [Obsidian 属性与接口](references/obsidian-mapping.md)、[发布工作流](references/obsidian-workflow.md)：要求笔记、Bases索引、默认staging、哈希清单、冲突拒绝、受控写入及回滚。
- [质量门禁](references/quality-gates.md)：源文、翻译、工程判断与发布状态分开核验。
- [输出契约](references/output-contract.md)、[第三方状态](references/skill-routing.md)：文件位置及已实现/未运行后端的边界。
- [开发验收报告](docs/acceptance-report.md)：测试证据、方案条目对应、迁移和仍需真实环境验收的事项。

Docling/MinerU 仅提供本地探测和导出结构的文件导入，不声称已运行解析后端。TQC仍是文件交接协议，没有内置翻译API。Obsidian三技能是已读取的本机指令规范，适配器是本包脚本；不假设跨技能RPC。CLI缺失或运行实例不明时返回pending，不能把合成mock/静态YAML通过写成应用内验收。

## 发布包和验证边界

V2.1原包保留于 `dist/`；[V2.4验收包](dist/engineering-standard-analysis-v2.4.zip) 和 [SHA256](dist/engineering-standard-analysis-v2.4.zip.sha256) 同样位于 `dist/`。本地完整差异补丁另存于工作目录的 `ESA_V2.4_2026-10-11/`。打包仅包含维护的Skill源码、模板、合成测试和开发文档，排除所有用户作业、标准正文、Vault内容和本地测试依赖。

没有真实 ISO/JIS/IEC 标准或实际产品实验方案随包发布。测试夹具的审签字段明确属于合成测试，不是真实审核。`aligned` 只表示可核对字段的方案文本一致；章节/附录/表图/规范引用全局完整性独立判断。`study`只交接真实approved知识，不自动运行tutor或覆盖学习库。

## 项目文件夹参考模板

[下载项目模板 ZIP](docs/reference-attachments/engineering-standard-analysis-project-template.zip) · [SHA256 校验值](docs/reference-attachments/engineering-standard-analysis-project-template.zip.sha256)

解压后复制整个模板作为新项目，先阅读 `00_开始使用.md` 和 `01_文件夹组织说明.md`。模板包含 12 个资料目录、各目录说明、项目登记、作业索引、资料台账、审核表单及交付登记；项目登记高亮 8 项通用必填字段，并说明条件必填和运行后记录项。说明文件采用 Obsidian Markdown。

模板为 2026-10-12 整理的空项目参考附件，未包含标准正文、真实试验记录或人工审签证据。实际作业仍在完整技能根目录的 `run/<job-id>/` 中新建，项目资料、交付副本及 Obsidian 预演分别管理。
