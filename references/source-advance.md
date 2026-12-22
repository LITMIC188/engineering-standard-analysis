# 自动放行普通源文至草稿

V2.5 #6 通过候选阶段与覆盖审核阶段生成机器验证快照和明确的草稿输入范围。它不生成 `source_review`、`source_checked` 或工程结论，也不更改旧 V2.4 严格冻结接口。

```text
python -X utf8 scripts/source_advance.py advance --request advance-request.json
python -X utf8 scripts/source_advance.py validate --request validate-request.json
```

`advance` 请求包含 `manifest_path`、`stage_id`、已提交的 `candidate_stage_manifest_path`、`review_stage_manifest_path` 和布尔字段 `allow_controlled_test`。它只接受同一登记作业、标准版次和源 SHA 的 `source_text` 或 `source_ocr` 阶段，以及绑定该候选、预期清单和可选风险映射的 `source_review` 阶段。它调用 `source_review.load_review_stage()` 重验输入并重算覆盖报告和卡片；风险映射只能沿用 review 阶段已绑定的内容。

只有风险显式标记为 `ordinary`、通过来源与结构检查、落入 review 绑定预期清单正向覆盖范围、所在范围没有开放卡片或未决页证据的块，才会进入 `draft-input.json` 的 `ready_for_draft`。未知风险、安全关键和工程风险不会自动放行。全局缺页、源或版本身份不一致等问题阻断该登记标准阶段；局部异常只阻断受影响块。其它独立作业有自己的来源、范围与决策。

页面清单的 `pages` 域必须正向声明可对齐的物理页和块范围；仅声明物理页时，该页候选块作为正向覆盖范围。空或未知页面范围不会推导出对所有候选块的覆盖。其它域显式标记为空只表示本次范围为空，不单独阻断草稿输入。来源定位不清、范围无法映射或范围外块均保留为 blocked。

输出 `machine-snapshot.json` 和 `draft-input.json`，记录 `machine_validation` 为 `pass`、`partial` 或 `blocked`，并始终保持 `human_review_status: unreviewed`、`review_status: draft`、`source_complete: false`。清单状态 `complete` 表示快照工件已提交；机器状态独立表达可放行范围。`pass` 或 `partial` 有明确可放行范围时返回退出码 0；全部阻断时仍提交可审阅快照，并返回退出码 2。

主候选与审查绑定的次候选必须使用相同 `input_kind`；任一候选为 `execution_kind: controlled_test` 时，整组消费都按受控测试处理。它只可用于 `input_kind: synthetic` 且请求显式设置 `allow_controlled_test: true` 的测试草稿；输出的 `test_only` 标记为 true，授权选项随快照保存并由 advance 请求哈希重验。受控结果不能与 `user_provided` 输入混合。

后续消费者应调用 `validate`，请求给出当前 `manifest_path` 与快照 `stage_manifest_path`。它会再次核验已登记源、候选及 review 依赖，并从 review 绑定风险与预期清单重算草稿范围；仅当提交内容与重算结果一致时返回 `ready_for_draft`。SHA-256 绑定内容完整性，不构成签名或身份认证。

请求与输出结构见 `schemas/source_advance_request.schema.json`、`schemas/source_advance_validate_request.schema.json`、`schemas/source_machine_snapshot.schema.json` 和 `schemas/source_draft_input.schema.json`。

For a recomputed source review with bound agent page evidence, only the exact `low_confidence` / `below_minimum_confidence` signal on its explicitly resolved pages is waived. Independent engineering, safety, unknown-risk and expected-scope checks remain. Blocks recorded as layout overlays, nontext or unresolved receive `agent_editorial_overlay_pending`; overlays are never substituted for candidate source text. No human approval or source completeness is inferred.
