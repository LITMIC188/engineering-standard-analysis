---
name: engineering-standard-analysis
description: 工程标准分析 V3 极简版。读标准原文（含扫描页看图转写）、翻译与参数硬校验、按审核包提取工程要求、按需实验方案对标，并同步至独立 Obsidian 审核库供人工签核与回读；不用于自动认证，也不用于仅凭方案判断产品合格。
---

# Engineering Standard Analysis — V3 极简版

把一份标准原文（Source Standard）走完 4 步主干闭环，交付到独立审核库
（Review Vault）供人工签核。脚本只做确定性工具活（提取、硬校验、同步、
回读），翻译、转写、要求提取与对标等脑力工作由 AI 按本文件执行。

术语以 `GLOSSARY.md` 为准，架构边界见
`docs/adr/0001-slim-v3-architecture.md`。所有命令在仓库根目录执行，
环境为 Python 3.10+ 与 `pymupdf`，其余全标准库。

## 4 步主干闭环

### 1. 读标准原文

```bash
python -X utf8 scripts/pdf_extract.py <pdf_path> --out <work_dir>
```

- 产出 `<work_dir>/manifest.json`（逐页 `pdf_page`、`char_count`、
  `is_scan_page`、`text`、`image_path`，以及 `scan_pages` 清单）；
  扫描页（Scan Page）另导出高清 PNG 到 `<work_dir>/pages/page-NNN.png`。
- 可选参数：`--dpi`（默认 200）、`--min-chars`（默认 40，去空白后有效
  字符数低于该阈值判定为扫描页 `scan_page`）、`--render-all`
  （导出全部页 PNG，默认仅导出扫描页）。
- 扫描页直接由多模态 AI 看导出的高清 PNG 页图转写，不安装本地 OCR
  引擎。转写内容标注真实物理页码 `[p.N]`；看不清的字符、公式与表格
  单元格明确标为待人工核对，不得猜测补全。
- 页码一律使用从 1 开始的真实物理页码 `pdf_page`，不使用标准内印刷
  页码或章节编号代替。

### 2. 翻译与参数硬校验

- 外文标准由 AI 翻译为中文/双语，逐段标注 `[p.N]` 真实物理页码；
  **中文标准自动跳过翻译**，直接进入校验与提取（双语全文位置放中文
  原文整理稿，不臆造外文对照）。
- 随后必须调用参数硬校验（Numeric & Unit Check），不得跳过：

```bash
python -X utf8 scripts/check_numbers.py <pairs.json> --out <warnings.json>
```

- `<pairs.json>` 为 `{"pairs": [...]}`（或顶层数组），每条对照含
  `id`、`pdf_page`、`section`、`source`（原文）、`target`（译文或提取
  的工程要求）。中文标准跳过翻译时，`source` 放原文条款、`target` 放
  提取的要求文本，同样逐条校验。
- 校验确定性比对数值、正负号、比较符与工程单位（大小写敏感，
  如 `MPa` 与 `kPa` 判为不一致）。报告写入 `<warnings.json>`，含
  `checked_pairs`、`warning_count` 与逐条 `warnings`（带 `id`、
  `pdf_page`、`category`、`message`）。
- 默认有告警时退出码仍为 0，必须实际查看 `warning_count` 与告警明细，
  不能只看退出码；需要有告警即失败时加 `--strict`。告警先修正译文
  或提取文本并复检，无法消除的告警原样保留并置顶交付，不得静默忽略。

### 3. 提取工程要求与按需实验方案对标

- AI 按试验项目或安全主题把工程要求拆分为审核包（Review Package）；
  每条要求必带 1-based `pdf_page` 与原文精确引用，并标 `[p.N]`，
  使人工能一键回到标准原文核对。
- **仅当用户提供了真实实验方案时**，才做实验方案对标（Test Plan
  Audit），产出差距清单（已覆盖项、缺失项、参数差距与整改建议）；
  用户未提供方案时不产出对标内容，更不得臆造方案或结论。
- 本步成果组装为 bundle JSON，供第 4 步同步。字段：
  - `standard_id`（必填，用作审核库下的单层目录名）、`title`、
    `language`、`source_pdf`；
  - `bilingual_markdown`：双语全文（中文标准为中文原文整理稿）；
  - `review_packages`：数组，每项含 `filename`、`title`、`content`；
  - `test_plan_audit_markdown`：实验方案对标正文，仅在用户提供真实
    实验方案时填写，省略或留空则不生成对标文件；
  - `attachments`：扫描页 PNG 等页图附件路径数组（如
    `<work_dir>/pages/page-002.png`）。
- bundle 中即使写了 `status` 也会被忽略：所有交付笔记强制
  `status: draft`（见质量护栏）。

### 4. 同步至独立 Obsidian 审核库与人工签核回读

```bash
python -X utf8 scripts/obsidian_sync.py sync --vault <vault_dir> --bundle <bundle.json> --warnings <warnings.json> --manifest <manifest.json>
```

- `--vault` 为独立审核库目录（与日常正式知识库隔离），`--bundle`
  为第 3 步的 bundle JSON；`--warnings`、`--manifest` 分别传入第 2、
  1 步的报告与清单，使告警与扫描页清单置顶进审核总览。
- 在 `<vault_dir>/<standard_id>/` 下输出 4 样极简文件夹结构：
  - `00-审核总览.md`：审核总览（Review Overview），参数硬校验告警与
    扫描页清单置顶，含全部审核文件链接与人工签核区
    （`signoff_decision: pending`、`signoff_notes:`）；
  - `01-双语全文.md`：双语全文（中文标准为中文原文整理稿）；
  - `02-审核包/`：每个审核包一个 Markdown 文件；
  - `03-实验方案对标.md`：仅当 bundle 含非空
    `test_plan_audit_markdown` 时生成，否则为 3 样结构。
  - 另有 `assets/` 页图附件与 `.sync-manifest.json` 防覆盖哈希清单。
- 人工在 Obsidian 审核并在 `00-审核总览.md` 填写签核结论
  （`approved` / `revise` / `hold`）与备注后，回读签核状态
  （Review Status）：

```bash
python -X utf8 scripts/obsidian_sync.py readback --vault <vault_dir> --standard <standard_id>
```

- 回读输出 JSON，含 `decision`（`approved` / `revise` / `hold`，
  未签核为 `pending`）与 `notes` 备注。也可改用
  `--overview <path>` 直接指定 `00-审核总览.md` 路径。

## 3 条质量护栏

1. **默认 `status: draft`，永不自审通过。** AI 与脚本产出的全部笔记
   强制 `status: draft`；签核结论只能由人工在 Obsidian 中填写，
   AI 与脚本严禁自行将其变更为 `approved`。
2. **每条要求带页码与原文引用，告警置顶。** 每条工程要求必带
   1-based `pdf_page` 与原文精确引用；参数硬校验告警与扫描页清单
   置顶在 `00-审核总览.md`，不得埋没或静默忽略。
3. **轻量防覆盖哈希保护人工手改。** 同步以 `.sync-manifest.json`
   记录各文件 SHA-256；任一目标文件已被人工修改时，同步中止并拒绝
   覆盖任何文件。遇到冲突先回读人工签核与备注，再与用户确认处理
   方式，不得强行覆盖。

## Out of Scope

- 不做自动认证，不凭实验方案或对标结果判断产品合格；合格与否由
  人工签核与正式检测/认证流程决定。
- 不代替人工签核：不填写、不修改 `signoff_decision` 与签核备注。
- 不安装或依赖本地 OCR 引擎；扫描页只走多模态 AI 看图转写。
- 用户未提供真实实验方案时，不做实验方案对标，不臆造方案内容。
- 不写入日常正式知识库，只写入独立审核库；不修改标准原文 PDF。
- 不处理与当前标准无关的多版本对比、学习复习或质量体系评估类需求。

## 完成汇报清单

交付时向用户汇报：标准编号与审核总览路径、扫描页清单、参数硬校验
`warning_count` 与未消除告警、审核包数量、是否生成
`03-实验方案对标.md`，以及当前签核状态（应为 `draft` /
`pending`，等待人工签核）。
