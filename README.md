# engineering-standard-analysis

工程标准分析 V3 极简版：**3 个纯工具 Python CLI + `SKILL.md`**。

AI 按 `SKILL.md` 的 4 步主干闭环干活——读标准原文（含扫描页看图
转写）→ 翻译与参数硬校验 → 按审核包提取工程要求、按需实验方案
对标 → 同步至独立 Obsidian 审核库供人工签核与回读。脚本只做确定性
工具活，不做自动认证，也不凭方案判断产品合格。

## 目录结构

```text
.
├── SKILL.md                                  # V3 极简版工作流（4 步闭环、3 条质量护栏）
├── GLOSSARY.md                               # 领域词汇表
├── docs/
│   └── adr/0001-slim-v3-architecture.md      # ADR-0001：V3 极简架构决策
├── scripts/
│   ├── pdf_extract.py                        # PDF 逐页提取、扫描页标记与高清 PNG 切图
│   ├── check_numbers.py                      # 原文/译文参数硬校验（数值、单位、正负号、比较符）
│   └── obsidian_sync.py                      # Obsidian 4 样审核目录同步、防覆盖与签核回读
└── tests/
    ├── test_baseline.py                      # 基线冒烟测试
    ├── test_pdf_extract.py                   # pdf_extract CLI 测试
    ├── test_check_numbers.py                 # check_numbers CLI 测试
    ├── test_obsidian_sync.py                 # obsidian_sync CLI 测试
    └── test_e2e_pipeline.py                  # 端到端联调：串起全部 3 个 CLI
```

## 环境依赖

- Python 3.10+
- `pymupdf`（仅 `scripts/pdf_extract.py` 与合成 PDF 的测试需要）

```bash
pip install pymupdf
```

其余全部使用 Python 标准库；不安装本地 OCR 引擎，扫描页由多模态 AI
看导出的高清 PNG 页图转写。

## 3 个 CLI 快速用法

### 1. 读标准原文：`pdf_extract.py`

```bash
python -X utf8 scripts/pdf_extract.py <pdf_path> --out <work_dir>
```

逐页提取文本并保留 1-based 真实物理页码 `pdf_page`，产出
`<work_dir>/manifest.json`；扫描页（`scan_page`）导出高清 PNG 到
`<work_dir>/pages/page-NNN.png`。可选参数：`--dpi`（默认 200）、
`--min-chars`（默认 40）、`--render-all`（导出全部页 PNG）。

### 2. 参数硬校验：`check_numbers.py`

```bash
python -X utf8 scripts/check_numbers.py <pairs.json> --out <warnings.json>
```

`<pairs.json>` 为 `{"pairs": [...]}`，每条对照含 `id`、`pdf_page`、
`section`、`source`、`target`。确定性比对数值、正负号、比较符与工程
单位（大小写敏感，如 `MPa` 与 `kPa` 判为不一致），报告含
`checked_pairs`、`warning_count` 与逐条告警。默认有告警时退出码仍
为 0，请查看 `warning_count`；加 `--strict` 则有告警时返回非 0。

### 3. 同步与签核回读：`obsidian_sync.py`

```bash
python -X utf8 scripts/obsidian_sync.py sync --vault <vault_dir> --bundle <bundle.json> --warnings <warnings.json> --manifest <manifest.json>
python -X utf8 scripts/obsidian_sync.py readback --vault <vault_dir> --standard <standard_id>
```

`sync` 把 bundle JSON（`standard_id`、`title`、`language`、
`source_pdf`、`bilingual_markdown`、`review_packages`、可选的
`test_plan_audit_markdown` 与 `attachments`）同步为独立审核库中的
4 样极简文件夹：`00-审核总览.md`（参数硬校验告警与扫描页清单置顶）、
`01-双语全文.md`、`02-审核包/`，以及仅在提供非空实验方案对标时
生成的 `03-实验方案对标.md`，另有 `assets/` 页图附件与
`.sync-manifest.json` 防覆盖哈希清单。全部笔记强制 `status: draft`；
目标文件已被人工修改时同步中止、拒绝覆盖。

`readback` 回读人工在 `00-审核总览.md` 填写的签核结论
（`approved` / `revise` / `hold`，未签核为 `pending`）与备注；
也可用 `--overview <path>` 直接指定审核总览路径。

完整工作流、bundle 字段说明与质量护栏见 `SKILL.md`，术语见
`GLOSSARY.md`。

## 运行测试

```bash
python -X utf8 -m unittest discover -s tests -v
```

含端到端联调测试 `tests/test_e2e_pipeline.py`：用合成 2 页标准 PDF
串行跑通 `pdf_extract` → `check_numbers` → `obsidian_sync sync` →
模拟人工签核 → 防覆盖校验 → `obsidian_sync readback` 全链路。

## 历史归档

历史完整快照归档在 `archive/v2.5-full-snapshot` 分支，仅作追溯
参考；日常开发与使用以本 V3 极简版为准。
