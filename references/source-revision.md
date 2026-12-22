# 人工确认后的源文本修订

`source_revision.py` 将已登记来源的候选阶段复制为一个新修订阶段，并让下游草稿消费者从该阶段读取候选文本。它只记录人工确认的文本更正，不运行 OCR，也不代表来源已完整、已审查或已冻结。

```text
python -X utf8 scripts/source_revision.py import --request revision-import.json
python -X utf8 scripts/source_revision.py validate --request revision-validate.json
```

导入请求由 `schemas/source_revision_import_request.schema.json` 定义，包含登记清单、唯一修订 `stage_id`、基础阶段清单、修订包路径和 `allow_controlled_test`。修订包由 `schemas/source_revision_corrections.schema.json` 定义，绑定源 PDF 与基础阶段清单的 SHA-256，并列出 `replace` 或 `insert` 操作。校验请求给出修订阶段清单路径及 `allow_controlled_test`，用于下游消费前重新读取并核验该阶段。所有对象均拒绝未声明字段；确认问答文件及文本、来源和块标识都由哈希或格式约束绑定。

每条修订必须有对应的确认问题与响应文件，并通过文件路径和 SHA-256 引用。`test_only: true` 的合成确认只能在导入和校验请求显式允许受控测试时使用；这类修订产物标记为 `execution_kind: controlled_test`，即使基础 PDF 文本阶段来自本机实际提取。只有用户提供的来源及真实确认才能沿用 `actual_local`。产物的 `producer.kind` 为 `revision`、`component` 为 `esa-source-revision`，此处描述的是修订过程，不表示 OCR 或重新提取；基础生产者信息应保存在修订报告中。

修订阶段保留原始 PDF、原始页图及完整基础阶段引用，不覆盖基础阶段文件。被替换文本和新插入文本取得新的块 ID；原标注仍绑定原阶段，不会自动迁移到新块。未修订文本的块 ID、文本、来源定位与证据引用保持不变。插入或删除段落可能要求在受影响页内重新编号 `read_order`，修订报告应完整记录旧值到新值；不受影响页面的块应保持完全不变。页面图像继续对应原始 PDF 页面，不能被修订文本替代。

导入后的候选仍为 `review_status: unreviewed`、`source_complete: false`。它不会自动生成 `source_checked`、完整性结论或 H1 冻结状态。消费者应调用 `validate`，由实现重新加载并核验修订阶段及其基础引用、确认材料和修订报告，然后才将修订文本提供给草稿流程。

真实转写修订要求基础候选已提交对应物理页的页图，并校验确认记录引用同一图像及哈希。没有已绑定页图的纯文本阶段不能用于真实转写修订；显式受控测试可使用合成图像。插入位置与顺序必须与确认问题或其绑定的覆盖证据一致。

请求与包结构见 `schemas/source_revision_import_request.schema.json`、`schemas/source_revision_validate_request.schema.json`、`schemas/source_revision_corrections.schema.json`；候选生产者标记约束见 `schemas/source_candidates.schema.json`。

可选的 `table_cell` 仅用于单原块 `replace`，字段为 `table_id`、`row_key`、`column_key`。确认问题的 `table_cell_confirmations` 必须包含与该修订完全匹配的一项，绑定 `correction_id`、条款或表格 `clause_id`、完整单元格定位、原 `block_id`、精确 `raw_text` 和字面 `transcription`；所选 decision 还必须在 `accepted_cell_correction_ids` 中明确列出该 `correction_id`。单元格转写按字面保存，不添加条款号。重复的单元格、修订 ID 或独立更正共用原块会被拒绝。单元格修订的报告带有 `table_cell` 字段，普通条款修订沿用原报告和预览格式。

同一个确认问答可以一次接受多格。该问答的条目 ID、所选 decision 的接受 ID，必须与本次包中引用同一确认记录的单元格修订 ID 集合一致；缺少、多余或重复编号均拒绝。每格仍独立核对原块、位置和精确新旧文字，不以顶层原文替代各单元格的确认。

当同行多格被 OCR 连为一个块时，每格仍提交一条带 `table_cell` 的 `replace`，并加上 `table_cell_slice`。其中 `start`、`end` 是原块文本中从零起算的字符偏移，不含结束位置。 `page_bbox` 是已确认 PNG 原页的像素坐标，按左、上、右、下排列。对应确认条目须同时记录相同的 `table_cell_slice` 和该片段的精确 `raw_text`。

拆分须在同一次导入中提交，至少包含两格。各格须使用同一原块、表行、物理页及确认记录。文本片段按阅读顺序完整覆盖原块，页图定位按从左至右排列且不重叠，并共享一段垂直范围。原块不能同时用于独立更正。报告将一个旧块映射到多个新块，记录每格的字面转写和定位。覆盖复核保留单元格身份及独立风险门禁。
