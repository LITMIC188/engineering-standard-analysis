# 源文覆盖与候选差异审查

V2.5 #5 的 `scripts/source_review.py` 根据已登记作业、#3/#4 候选阶段、调用者提供的预期清单和可选第二候选，生成 `coverage-report.json`、`cards.json`、`preview.md` 及最后提交的 `stage-manifest.json`。命令发现待审事项仍以退出码 `0` 完成工件提交；依赖证据受阻为 `2`，非法输入为 `3`，内容漂移或阶段冲突为 `4`。

```json
{
  "schema_version": "1.0",
  "manifest_path": "<registered-job>/manifest.json",
  "stage_id": "review-001",
  "candidate_stage_manifest_path": "<registered-job>/source-stages/text-001/stage-manifest.json",
  "expected_inventory_path": "expected-inventory.json",
  "second_candidate_stage_manifest_path": "<registered-job>/source-stages/ocr-001/stage-manifest.json",
  "risk_map_path": "risk-map.json"
}
```

至少提供 `manifest_path`、`stage_id`、`candidate_stage_manifest_path` 和 `expected_inventory_path`。第二候选与风险映射可省略。预期清单六个域名为 `pages`、`chapters`、`normative_annexes`、`tables`、`figures` 和 `references`；未提供的域形成 `inventory_domain_unknown` 开放卡片，空数组且 `status: "empty"` 仅记录本次空 scope，并生成 notice，不能声称源文完整，也不会仅因空 scope 阻断后续合法范围。

每个清单对象包含稳定 `item_id`、`kind`、`label`、`status`、`evidence_refs` 和 `source`。来源至少绑定原 PDF 的 `sha256`，并提供物理页、`block_ids` 或跨页 `spans`。跨页对象的每个 span 都要有合法 `pdf_page`，可选块 ID。错误源 SHA、越界页、重复身份和损坏候选阶段会被拒绝或阻断。缺页、候选页无块、空页、低可信、失败页及清单域未知都保留可定位开放卡片；它们不能作为覆盖通过证据。

位置对齐使用同一作业中的 PDF 物理页、清单 locator/span 和候选阅读顺序/文本锚点。候选解析器的 `block_id` 不要求相同。若提供第二候选，CLI 会比较同页、同阅读顺序的候选文本，生成数值、单位、负号、标题序列和未分类文本差异卡片；不做单位换算、工程裁定或“两个解析器一致即原文正确”的推断。不能可靠对齐时保留 unknown。

风险映射形如：

```json
{
  "schema_version": "1.0",
  "source_sha256": "<registered-source-sha256>",
  "blocks": [{"block_id": "B-…", "risk_tier": "ordinary", "rationale": "routing note"}]
}
```

允许的 tier 为 `ordinary`、`safety_critical`、`engineering`、`unknown`。每项必须包含非空 `rationale`，映射必须使用 `schema_version: "1.0"`；缺理由或版本错误会被拒绝，不会回退成普通风险。无映射默认 unknown。安全/工程标签不会被普通标签覆盖；同块冲突产生开放卡片并保留较高路由级别。风险只是后续机器路由输入，不是专业审签。风险映射结构见 `schemas/source_risk_map.schema.json`。

`coverage-report.json` 始终包含 `review_complete: false` 与 `human_review_status: "unreviewed"`。下游 #6 可调用 `scripts.source_review.load_review_stage(Path(...))` 只读重验已提交阶段。该入口复核 job 注册、阶段输入/输出哈希，并由实际候选、清单和风险文件重算报告与卡片；输入变化或重算结果不同会抛出 `ContractError`，不能只依赖被改写的报告字符串。

请求与预期清单结构见 `schemas/source_review_request.schema.json` 和 `schemas/source_expected_inventory.schema.json`；输出结构见 `schemas/source_coverage_report.schema.json`、`schemas/source_review_cards.schema.json` 与共享 `schemas/source_stage_manifest.schema.json`。

## Attributed agent page review

An optional `page_review_path`, `page_review_sha256`, and `page_review_reviewer_id` triplet binds explicit agent evidence for the current candidate. See [page review evidence](source-page-review.md). A fully checked, non-empty low-confidence page can replace only its OCR confidence card with an attributed notice. Candidate bytes, engineering routes, other warnings and overall source/human approval remain unchanged. Layout, nontext and unresolved block overlays are retained separately and blocked from ordinary source consumption. Omitting the triplet preserves prior output bytes.
