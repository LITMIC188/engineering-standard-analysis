# 页级代理复核证据

页级代理复核用于处理候选页仅因 OCR 低置信度而无法进入后续草稿的情况。它把复核声明绑定到当前登记作业、候选身份、源文件哈希、候选阶段清单、当前页图、该页现存的开放 `page_evidence_unavailable` 卡片，以及页内每个候选文本块的哈希。

证据文件必须符合 `schemas/source_page_review.schema.json`。顶层和嵌套对象都拒绝未声明字段。每个页记录须引用当前候选阶段实际提交的页图及其 SHA256，并准确引用当前开放卡片的 ID 与规范 JSON 哈希。页内 block ID 必须完整、唯一且不跨页；`text_sha256` 对应当前候选中的原始文本。仅当候选页状态是 `low_confidence` 且警告恰为 `below_minimum_confidence` 时，才接受页复核。

每个块都要有非空说明，并选择 `matched`、`layout_only`、`nontext` 或 `unresolved`。`matched` 可省略 `display_text`，若提供则必须与候选原文完全相同。`layout_only` 和 `nontext` 可附展示文本，但不会改写候选原文，且相关 block 会保留在 `blocked_block_ids`。任何 `unresolved` 块都会令整页保持未解决。缺页、空页、失败页和带有其他警告的页均不能通过此证据解除阻断。

`test_only` 必须精确反映候选来源：合成输入或受控测试生产者为 `true`，用户来源加本地实际生产为 `false`；真实来源与受控测试的混用会被拒绝。报告始终设置 `human_reviewed=false`、`professional_signoff=false`、`source_complete=false`。

其中 `reviewer.kind=agent` 与 `reviewer.id` 是显式归因字段，并与请求中的 reviewer ID 精确绑定。它们只能说明证据声明归属于哪个代理，**不构成密码认证、签名验证或对代理身份的独立认证**。本机制不生成或暗示人工复核记录，也不执行外部 API 调用。

验证结果包含可审计的全部已提交页条目、已解决/未解决页号、仍受阻的 block ID，以及作为阶段依赖登记的证据文件和各页图像路径与哈希。候选文本本身不会因代理复核而被修改。

A low-confidence page with zero candidate blocks is also rejected; an empty review list cannot establish page evidence.
