"""obsidian_sync.py 外部行为 CLI 接缝测试（V3-04，#34）。

标准库 unittest + subprocess 调用
``sys.executable -X utf8 scripts/obsidian_sync.py ...``，
使用 ``tempfile.TemporaryDirectory()`` 作为临时独立审核库，
只断言外部行为：退出码、stdout JSON、生成文件与 stderr。
"""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "obsidian_sync.py"
STANDARD_ID = "ISO-10524-1"


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPT), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def make_bundle(**overrides):
    bundle = {
        "standard_id": STANDARD_ID,
        "title": "医用气体压力调节器",
        "language": "en",
        "source_pdf": "ISO-10524-1.pdf",
        "bilingual_markdown": "## 5.2 耐压\n\nWorking pressure ≤ 15 MPa。\n工作压力应 ≤ 15 MPa。",
        "review_packages": [
            {
                "filename": "耐压与泄漏试验.md",
                "title": "耐压与泄漏试验",
                "content": "- 要求：工作压力 ≤ 15 MPa（PDF 第 12 页）",
            },
            {
                "slug": "material-safety",
                "title": "材料与生物相容性",
                "content": "- 要求：材料应通过生物相容性评价（PDF 第 20 页）",
            },
        ],
    }
    bundle.update(overrides)
    return bundle


class TestObsidianSyncCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name)
        self.vault = self.work / "vault"
        self.standard_dir = self.vault / STANDARD_ID
        self.overview = self.standard_dir / "00-审核总览.md"

    def write_json(self, payload, name):
        path = self.work / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def sync(self, bundle=None, *extra_args):
        bundle_path = self.write_json(bundle or make_bundle(), "bundle.json")
        result = run_cli(
            "sync", "--vault", str(self.vault), "--bundle", str(bundle_path),
            *extra_args,
        )
        report = json.loads(result.stdout) if result.stdout.strip() else None
        return result, report

    def sync_ok(self, bundle=None, *extra_args):
        result, report = self.sync(bundle, *extra_args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"], report)
        return report

    def readback(self, *args):
        result = run_cli("readback", *args)
        report = json.loads(result.stdout) if result.stdout.strip() else None
        return result, report

    # -- help -------------------------------------------------------------

    def test_help_for_main_and_subcommands(self):
        result = run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sync", result.stdout)
        self.assertIn("readback", result.stdout)

        result = run_cli("sync", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in ("--vault", "--bundle", "--warnings", "--manifest"):
            self.assertIn(flag, result.stdout)
        # 不提供任何自动改为 approved 的参数。
        self.assertNotIn("--approve", result.stdout)
        self.assertNotIn("--status", result.stdout)

        result = run_cli("readback", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for flag in ("--vault", "--standard", "--overview"):
            self.assertIn(flag, result.stdout)

    # -- 3 样 / 4 样结构 ----------------------------------------------------

    def test_sync_without_test_plan_generates_three_items(self):
        report = self.sync_ok(make_bundle(test_plan_audit_markdown="  "))
        self.assertFalse(report["has_test_plan_audit"])
        self.assertEqual(report["warning_count"], 0)
        self.assertEqual(report["scan_page_count"], 0)
        self.assertEqual(Path(report["standard_dir"]), self.standard_dir.resolve())

        self.assertTrue(self.overview.is_file())
        self.assertTrue((self.standard_dir / "01-双语全文.md").is_file())
        self.assertTrue(
            (self.standard_dir / "02-审核包" / "耐压与泄漏试验.md").is_file()
        )
        self.assertTrue(
            (self.standard_dir / "02-审核包" / "material-safety.md").is_file()
        )
        self.assertFalse((self.standard_dir / "03-实验方案对标.md").exists())
        self.assertIn("00-审核总览.md", report["written_files"])
        self.assertIn("02-审核包/耐压与泄漏试验.md", report["written_files"])

        manifest = json.loads(
            (self.standard_dir / ".sync-manifest.json").read_text(encoding="utf-8")
        )
        for relative, digest in manifest["files"].items():
            actual = hashlib.sha256(
                (self.standard_dir / relative).read_bytes()
            ).hexdigest()
            self.assertEqual(actual, digest, relative)

        overview = self.overview.read_text(encoding="utf-8")
        self.assertIn("无参数硬校验告警", overview)
        self.assertIn("无扫描页", overview)
        self.assertIn("[[01-双语全文|01-双语全文.md]]", overview)
        self.assertIn("[[02-审核包/耐压与泄漏试验|耐压与泄漏试验]]", overview)
        self.assertIn("signoff_decision: pending", overview)
        self.assertIn("signoff_notes:", overview)

    def test_sync_with_test_plan_generates_four_items(self):
        report = self.sync_ok(
            make_bundle(
                test_plan_audit_markdown="| 要求 | 方案 | 差距 |\n|---|---|---|\n"
                "| 耐压 15 MPa | 已覆盖 | 无 |"
            )
        )
        self.assertTrue(report["has_test_plan_audit"])
        test_plan = self.standard_dir / "03-实验方案对标.md"
        self.assertTrue(test_plan.is_file())
        self.assertIn("耐压 15 MPa", test_plan.read_text(encoding="utf-8"))
        self.assertIn(
            "[[03-实验方案对标|03-实验方案对标.md]]",
            self.overview.read_text(encoding="utf-8"),
        )

        # 未被人工修改时，改回无实验方案重新同步应移除旧对标文件。
        report = self.sync_ok(make_bundle())
        self.assertFalse(report["has_test_plan_audit"])
        self.assertFalse(test_plan.exists())

    def test_status_forced_to_draft_even_if_bundle_says_approved(self):
        self.sync_ok(
            make_bundle(
                status="approved",
                bilingual_markdown=(
                    "---\nstatus: approved\n---\n\n双语正文，工作压力 ≤ 15 MPa。"
                ),
                test_plan_audit_markdown="对标正文。",
            )
        )
        markdown_files = sorted(self.standard_dir.rglob("*.md"))
        self.assertGreaterEqual(len(markdown_files), 5)
        for path in markdown_files:
            text = path.read_text(encoding="utf-8")
            self.assertIn("status: draft", text, str(path))
            self.assertNotIn("status: approved", text, str(path))

    # -- 告警 / 扫描页置顶与附件 ---------------------------------------------

    def test_warnings_and_scan_pages_pinned_on_top_and_assets_copied(self):
        page_image = self.work / "page-003.png"
        page_image.write_bytes(b"\x89PNG fake page image")
        warnings_path = self.write_json(
            {
                "ok": False,
                "checked_pairs": 2,
                "warning_count": 1,
                "warnings": [
                    {
                        "id": "5.2",
                        "pdf_page": 12,
                        "section": "耐压",
                        "category": "unit",
                        "message": "单位不一致（译文缺少/不一致：MPa；译文多出/不一致：kPa）",
                        "source_tokens": ["MPa"],
                        "target_tokens": ["kPa"],
                    }
                ],
            },
            "check-numbers-report.json",
        )
        manifest_path = self.write_json(
            {
                "source_pdf": "ISO-10524-1.pdf",
                "page_count": 30,
                "scan_pages": [3, 7],
                "pages": [
                    {
                        "pdf_page": 3,
                        "char_count": 2,
                        "is_scan_page": True,
                        "text": "",
                        "image_path": "pages/page-003.png",
                    },
                    {
                        "pdf_page": 4,
                        "char_count": 500,
                        "is_scan_page": False,
                        "text": "正文",
                        "image_path": None,
                    },
                    {
                        "pdf_page": 7,
                        "char_count": 0,
                        "is_scan_page": True,
                        "text": "",
                        "image_path": "pages/page-007.png",
                    },
                ],
            },
            "manifest.json",
        )
        bundle = make_bundle(
            warnings=[{"id": "6.1", "pdf_page": 15, "message": "数值不一致：60 与 50"}],
            scan_pages=[3],
            attachments=[str(page_image)],
        )
        report = self.sync_ok(
            bundle,
            "--warnings", str(warnings_path),
            "--manifest", str(manifest_path),
        )
        self.assertEqual(report["warning_count"], 2)
        self.assertEqual(report["scan_page_count"], 2)
        self.assertIn("assets/page-003.png", report["written_files"])
        copied = self.standard_dir / "assets" / "page-003.png"
        self.assertEqual(copied.read_bytes(), page_image.read_bytes())

        overview = self.overview.read_text(encoding="utf-8")
        self.assertIn("单位不一致", overview)
        self.assertIn("PDF 第 12 页", overview)
        self.assertIn("数值不一致：60 与 50", overview)
        self.assertIn("PDF 第 3 页（扫描页）", overview)
        self.assertIn("PDF 第 7 页（扫描页）", overview)
        self.assertIn("![[assets/page-003.png]]", overview)
        # 告警与扫描页置顶：位于审核文件链接与人工签核区之前。
        self.assertLess(overview.index("参数硬校验告警"), overview.index("扫描页清单"))
        self.assertLess(overview.index("扫描页清单"), overview.index("## 审核文件"))
        self.assertLess(overview.index("## 审核文件"), overview.index("## 人工签核"))

    # -- 防覆盖 -------------------------------------------------------------

    def test_resync_idempotent_but_manual_edit_blocks_overwrite(self):
        self.sync_ok()
        # 未修改时二次 sync 幂等成功。
        self.sync_ok()

        manual_note = "\n人工批注：耐压数值已核对原文，请勿覆盖。\n"
        with self.overview.open("a", encoding="utf-8") as handle:
            handle.write(manual_note)
        bilingual_before = (self.standard_dir / "01-双语全文.md").read_text(
            encoding="utf-8"
        )

        changed = make_bundle(bilingual_markdown="被改掉的新双语正文。")
        result, report = self.sync(changed)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(report["ok"])
        self.assertIn("00-审核总览.md", report["conflicts"])
        self.assertIn("人工修改", result.stderr)
        # 人工批注完好无损，且其他文件也未被覆盖（原子中止）。
        self.assertIn("人工批注：耐压数值已核对原文，请勿覆盖。",
                      self.overview.read_text(encoding="utf-8"))
        self.assertEqual(
            (self.standard_dir / "01-双语全文.md").read_text(encoding="utf-8"),
            bilingual_before,
        )

    def test_existing_file_without_manifest_is_conflict(self):
        self.standard_dir.mkdir(parents=True)
        self.overview.write_text("人工先写好的总览。\n", encoding="utf-8")
        result, report = self.sync()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(report["ok"])
        self.assertIn("00-审核总览.md", report["conflicts"])
        self.assertEqual(
            self.overview.read_text(encoding="utf-8"), "人工先写好的总览。\n"
        )
        self.assertFalse((self.standard_dir / "01-双语全文.md").exists())

    # -- readback -----------------------------------------------------------

    def test_readback_pending_then_each_decision_with_chinese_notes(self):
        self.sync_ok()
        result, report = self.readback(
            "--vault", str(self.vault), "--standard", STANDARD_ID
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["standard_id"], STANDARD_ID)
        self.assertEqual(Path(report["overview_path"]), self.overview.resolve())
        self.assertEqual(report["status"], "draft")
        self.assertEqual(report["decision"], "pending")
        self.assertEqual(report["notes"], "")

        original = self.overview.read_text(encoding="utf-8")
        for decision, note in (
            ("approved", "已逐条核对原文，同意发布。"),
            ("revise", "第 5.2 条单位有误，\n请修正后复核。"),
            ("hold", "缺少引用标准，暂缓签核。"),
        ):
            edited = original.replace(
                "signoff_decision: pending", f"signoff_decision: {decision}"
            ).replace("signoff_notes:", f"signoff_notes: {note}")
            self.overview.write_text(edited, encoding="utf-8")
            result, report = self.readback("--overview", str(self.overview))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(report["decision"], decision)
            self.assertEqual(report["notes"], note)

    def test_readback_prefers_latest_appended_signoff_block(self):
        self.sync_ok()
        original = self.overview.read_text(encoding="utf-8")
        appended = (
            original
            + "\nsignoff_decision: approved\n"
            + "signoff_notes: 保留模板行并在下方追加签核。\n"
        )
        self.overview.write_text(appended, encoding="utf-8")
        result, report = self.readback("--overview", str(self.overview))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["decision"], "approved")
        self.assertEqual(report["notes"], "保留模板行并在下方追加签核。")

    def test_large_scan_page_list_is_summarized_compactly(self):
        page_image = self.work / "page-003.png"
        page_image.write_bytes(b"\x89PNG fake page image")
        manifest_path = self.write_json(
            {
                "source_pdf": "ISO-10524-1.pdf",
                "page_count": 15,
                "scan_pages": list(range(1, 16)),
                "pages": [
                    {
                        "pdf_page": p,
                        "char_count": 0,
                        "is_scan_page": True,
                        "text": "",
                        "image_path": f"pages/page-{p:03d}.png",
                    }
                    for p in range(1, 16)
                ],
            },
            "large-manifest.json",
        )
        bundle = make_bundle(attachments=[str(page_image)])
        report = self.sync_ok(bundle, "--manifest", str(manifest_path))
        self.assertEqual(report["scan_page_count"], 15)
        overview = self.overview.read_text(encoding="utf-8")
        self.assertIn("共 15 页扫描页（PDF 第 1–15 页）", overview)
        self.assertIn("![[assets/page-003.png]]", overview)
        self.assertNotIn("PDF 第 14 页（扫描页）", overview)

    def test_readback_illegal_decision_and_missing_file_fail(self):
        self.sync_ok()
        edited = self.overview.read_text(encoding="utf-8").replace(
            "signoff_decision: pending", "signoff_decision: maybe"
        )
        self.overview.write_text(edited, encoding="utf-8")
        result, report = self.readback("--overview", str(self.overview))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(report["ok"])
        self.assertIn("非法", result.stderr)

        result, report = self.readback(
            "--vault", str(self.vault), "--standard", "NO-SUCH-STANDARD"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(report["ok"])
        self.assertIn("不存在", result.stderr)

    # -- 非法 standard_id -----------------------------------------------------

    def test_illegal_standard_id_is_rejected(self):
        result, report = self.sync(make_bundle(standard_id="../escape"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(report["ok"])
        self.assertIn("非法 standard_id", result.stderr)
        self.assertFalse((self.work / "escape").exists())

        result, report = self.readback(
            "--vault", str(self.vault), "--standard", "../escape"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("非法 standard_id", result.stderr)


if __name__ == "__main__":
    unittest.main()
