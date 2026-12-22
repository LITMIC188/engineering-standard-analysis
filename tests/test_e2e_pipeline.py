"""端到端联调测试（V3-05，#35）。

标准库 ``unittest`` + ``subprocess`` + ``pymupdf``，在
``tempfile.TemporaryDirectory()`` 中串行调起全部 3 个 CLI，验证完整闭环：

``pdf_extract`` → ``check_numbers`` → ``obsidian_sync sync``
→ 模拟人工签核 → 防覆盖校验 → ``obsidian_sync readback``。

合成标准为 2 页 PDF：第 1 页含压力/温度条款文字层，第 2 页为纯图形
扫描页（scan_page）。对照 JSON 含 1 条正确翻译与 1 条刻意埋错的单位
差异（``MPa`` → ``kPa``），断言参数硬校验只产出 1 条告警。
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
PDF_EXTRACT = ROOT / "scripts" / "pdf_extract.py"
CHECK_NUMBERS = ROOT / "scripts" / "check_numbers.py"
OBSIDIAN_SYNC = ROOT / "scripts" / "obsidian_sync.py"
STANDARD_ID = "SYNTH-STD-001"
PNG_HEADER = b"\x89PNG\r\n\x1a\n"
SIGNOFF_NOTE = "已核对原文与扫描页，同意发布。"


def run_cli(script, *args):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(script), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def write_json(path, payload):
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def make_synthetic_standard_pdf(path):
    """合成 2 页标准 PDF：第 1 页工程条款文字层，第 2 页纯图形扫描页。"""
    doc = pymupdf.open()
    page1 = doc.new_page()
    page1.insert_text(
        (72, 72),
        "5.2 Working pressure shall not exceed 15 MPa.",
        fontsize=11,
    )
    page1.insert_text(
        (72, 96),
        "6.1 Operating temperature range is -20 C to +60 C.",
        fontsize=11,
    )
    # 补足文本，确保去空白后有效字符数不低于默认 --min-chars 40，
    # 使第 1 页不被误判为 scan_page。
    page1.insert_text(
        (72, 120),
        "Engineering standard requirement for pressure testing and inspection.",
        fontsize=11,
    )
    page2 = doc.new_page()
    page2.draw_rect(pymupdf.Rect(72, 72, 360, 240), fill=(0.2, 0.4, 0.8))
    page2.draw_circle(pymupdf.Point(216, 360), 60, fill=(0.8, 0.3, 0.2))
    doc.save(path)
    doc.close()


class TestE2ePipeline(unittest.TestCase):
    def test_full_pipeline_from_pdf_to_signoff_readback(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            pdf_path = work / "standard.pdf"
            extract_dir = work / "extract"
            vault = work / "vault"
            standard_dir = vault / STANDARD_ID
            overview_path = standard_dir / "00-审核总览.md"

            # -- 1. 读标准原文：pdf_extract 产出 manifest 与扫描页 PNG ----
            make_synthetic_standard_pdf(pdf_path)
            result = run_cli(
                PDF_EXTRACT, str(pdf_path), "--out", str(extract_dir)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads(result.stdout)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["page_count"], 2)
            self.assertEqual(summary["scan_pages"], [2])
            self.assertEqual(summary["rendered_images"], ["pages/page-002.png"])

            manifest_path = extract_dir / "manifest.json"
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["page_count"], 2)
            self.assertEqual(manifest["scan_pages"], [2])
            page1, page2 = manifest["pages"]
            self.assertEqual(page1["pdf_page"], 1)
            self.assertIs(page1["is_scan_page"], False)
            self.assertIn("15 MPa", page1["text"])
            self.assertEqual(page2["pdf_page"], 2)
            self.assertIs(page2["is_scan_page"], True)
            self.assertEqual(page2["image_path"], "pages/page-002.png")

            scan_png = extract_dir / "pages" / "page-002.png"
            self.assertTrue(scan_png.is_file())
            self.assertTrue(scan_png.read_bytes().startswith(PNG_HEADER))

            # -- 2. 翻译与参数硬校验：1 条正确 + 1 条埋错单位 -------------
            pairs_path = write_json(
                work / "pairs.json",
                {
                    "pairs": [
                        {
                            "id": "6.1",
                            "pdf_page": 1,
                            "section": "温度",
                            "source": "Operating temperature: -20 °C to +60 °C.",
                            "target": "工作温度：-20℃ 至 +60℃。",
                        },
                        {
                            "id": "5.2",
                            "pdf_page": 1,
                            "section": "耐压",
                            # 刻意埋错：原文 MPa 被译成 kPa，必须被告警。
                            "source": "Working pressure shall be <= 15 MPa.",
                            "target": "工作压力应 ≤ 15 kPa。",
                        },
                    ]
                },
            )
            warnings_path = work / "warnings.json"
            result = run_cli(
                CHECK_NUMBERS, str(pairs_path), "--out", str(warnings_path)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertFalse(report["ok"])
            self.assertEqual(report["checked_pairs"], 2)
            self.assertEqual(report["warning_count"], 1)
            warning = report["warnings"][0]
            self.assertEqual(warning["id"], "5.2")
            self.assertEqual(warning["pdf_page"], 1)
            self.assertEqual(warning["category"], "unit")
            self.assertIn("MPa", warning["message"])
            self.assertIn("kPa", warning["message"])
            # --out 报告文件与 stdout 报告一致，供下一步 sync 消费。
            self.assertEqual(
                json.loads(warnings_path.read_text(encoding="utf-8")), report
            )

            # -- 3. 提取审核包并同步至独立 Obsidian 审核库 ----------------
            bundle_path = write_json(
                work / "bundle.json",
                {
                    "standard_id": STANDARD_ID,
                    "title": "合成工程标准（端到端联调）",
                    "language": "en",
                    "source_pdf": "standard.pdf",
                    "bilingual_markdown": (
                        "## 5.2 耐压 [p.1]\n\n"
                        "Working pressure shall be <= 15 MPa。\n"
                        "工作压力应 ≤ 15 MPa。\n\n"
                        "## 6.1 温度 [p.1]\n\n"
                        "Operating temperature: -20 °C to +60 °C。\n"
                        "工作温度：-20℃ 至 +60℃。\n\n"
                        "## 扫描页转写 [p.2]\n\n"
                        "第 2 页为扫描页（scan_page），已附高清页图供人工核对。"
                    ),
                    "review_packages": [
                        {
                            "filename": "耐压与泄漏试验.md",
                            "title": "耐压与泄漏试验",
                            "content": (
                                "- 要求：工作压力应 ≤ 15 MPa"
                                "（pdf_page: 1，原文引用："
                                "“Working pressure shall be <= 15 MPa.”）"
                            ),
                        },
                        {
                            "filename": "温度与环境要求.md",
                            "title": "温度与环境要求",
                            "content": (
                                "- 要求：工作温度 -20℃ 至 +60℃"
                                "（pdf_page: 1，原文引用："
                                "“Operating temperature: -20 °C to +60 °C.”）\n"
                                "- 扫描页：第 2 页（pdf_page: 2）为扫描页，"
                                "须对照 assets/page-002.png 人工核对。"
                            ),
                        },
                    ],
                    "attachments": [str(scan_png)],
                    "test_plan_audit_markdown": (
                        "| 要求 | 实验方案 | 差距 |\n"
                        "|---|---|---|\n"
                        "| 工作压力 ≤ 15 MPa（pdf_page: 1） | 耐压试验 15 MPa | 无 |\n"
                        "| 工作温度 -20℃ 至 +60℃（pdf_page: 1） | 仅常温试验 | "
                        "缺低温与高温试验 |"
                    ),
                },
            )

            def sync():
                return run_cli(
                    OBSIDIAN_SYNC,
                    "sync",
                    "--vault", str(vault),
                    "--bundle", str(bundle_path),
                    "--warnings", str(warnings_path),
                    "--manifest", str(manifest_path),
                )

            result = sync()
            self.assertEqual(result.returncode, 0, result.stderr)
            sync_report = json.loads(result.stdout)
            self.assertTrue(sync_report["ok"])
            self.assertEqual(sync_report["standard_id"], STANDARD_ID)
            self.assertTrue(sync_report["has_test_plan_audit"])
            self.assertEqual(sync_report["warning_count"], 1)
            self.assertEqual(sync_report["scan_page_count"], 1)
            self.assertEqual(sync_report["conflicts"], [])

            # 4 样极简文件夹结构 + 扫描页附件全部存在。
            expected_files = [
                "00-审核总览.md",
                "01-双语全文.md",
                "02-审核包/耐压与泄漏试验.md",
                "02-审核包/温度与环境要求.md",
                "03-实验方案对标.md",
                "assets/page-002.png",
            ]
            for relative in expected_files:
                self.assertTrue(
                    (standard_dir / relative).is_file(), relative
                )
                self.assertIn(relative, sync_report["written_files"])
            self.assertEqual(
                (standard_dir / "assets" / "page-002.png").read_bytes(),
                scan_png.read_bytes(),
            )

            # 全部 Markdown 强制 status: draft，绝不自审通过。
            markdown_files = sorted(standard_dir.rglob("*.md"))
            self.assertEqual(len(markdown_files), 5)
            for path in markdown_files:
                text = path.read_text(encoding="utf-8")
                self.assertIn("status: draft", text, str(path))
                self.assertNotIn("status: approved", text, str(path))

            # 告警与扫描页置顶在审核总览，位于审核文件与人工签核区之前。
            overview = overview_path.read_text(encoding="utf-8")
            self.assertIn("单位不一致", overview)
            self.assertIn("MPa", overview)
            self.assertIn("kPa", overview)
            self.assertIn("PDF 第 2 页（扫描页）", overview)
            self.assertIn("![[assets/page-002.png]]", overview)
            self.assertLess(
                overview.index("参数硬校验告警"), overview.index("扫描页清单")
            )
            self.assertLess(
                overview.index("扫描页清单"), overview.index("## 审核文件")
            )
            self.assertLess(
                overview.index("## 审核文件"), overview.index("## 人工签核")
            )
            self.assertIn("signoff_decision: pending", overview)

            # -- 4. 模拟人工签核 → 防覆盖拦截 → readback 回读 -------------
            signed_overview = overview.replace(
                "signoff_decision: pending", "signoff_decision: approved"
            ).replace("signoff_notes:", f"signoff_notes: {SIGNOFF_NOTE}")
            overview_path.write_text(signed_overview, encoding="utf-8")

            result = sync()
            self.assertNotEqual(result.returncode, 0)
            conflict_report = json.loads(result.stdout)
            self.assertFalse(conflict_report["ok"])
            self.assertIn("00-审核总览.md", conflict_report["conflicts"])
            self.assertIn("人工修改", result.stderr)
            # 人工签核未被覆盖。
            self.assertEqual(
                overview_path.read_text(encoding="utf-8"), signed_overview
            )

            result = run_cli(
                OBSIDIAN_SYNC,
                "readback",
                "--vault", str(vault),
                "--standard", STANDARD_ID,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            readback = json.loads(result.stdout)
            self.assertTrue(readback["ok"])
            self.assertEqual(readback["standard_id"], STANDARD_ID)
            self.assertEqual(readback["decision"], "approved")
            self.assertEqual(readback["notes"], SIGNOFF_NOTE)


if __name__ == "__main__":
    unittest.main()
