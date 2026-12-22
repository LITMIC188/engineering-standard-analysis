"""PDF 文本提取与扫描页高清切图 CLI 的外部行为接缝测试（#32）。

标准库 unittest + subprocess 调用
``sys.executable -X utf8 scripts/pdf_extract.py ...``，
在临时目录用 pymupdf 现场合成 2 页混合 PDF 进行验证。
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "pdf_extract.py"
PNG_HEADER = b"\x89PNG\r\n\x1a\n"
KEY_TEXT = "ISO 10524-1 Clause 5.2 Pressure <= 15 MPa"


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPT), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def make_mixed_pdf(path):
    """合成 2 页混合 PDF：第 1 页有工程标准文字层，第 2 页纯图形无文字层。"""
    doc = pymupdf.open()
    page1 = doc.new_page()
    page1.insert_text((72, 72), KEY_TEXT, fontsize=11)
    # 补足文本，确保去空白后有效字符数不低于默认 --min-chars 40，
    # 使第 1 页不被误判为 scan_page。
    page1.insert_text(
        (72, 96),
        "Engineering standard requirement for pressure testing and leakage inspection.",
        fontsize=11,
    )
    page2 = doc.new_page()
    page2.draw_rect(pymupdf.Rect(72, 72, 360, 240), fill=(0.2, 0.4, 0.8))
    page2.draw_circle(pymupdf.Point(216, 360), 60, fill=(0.8, 0.3, 0.2))
    doc.save(path)
    doc.close()


class TestPdfExtractCli(unittest.TestCase):
    def test_help_exits_zero_and_shows_usage(self):
        result = run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage", result.stdout.lower())
        self.assertIn("--out", result.stdout)
        self.assertIn("--render-all", result.stdout)

    def test_extract_mixed_pdf_marks_scan_page_and_renders_png(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pdf_path = tmp_path / "standard.pdf"
            out_dir = tmp_path / "out"
            make_mixed_pdf(pdf_path)

            result = run_cli(str(pdf_path), "--out", str(out_dir))

            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads(result.stdout)
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["page_count"], 2)
            self.assertEqual(summary["scan_pages"], [2])
            self.assertEqual(summary["rendered_images"], ["pages/page-002.png"])

            manifest_path = Path(summary["manifest_path"])
            self.assertTrue(manifest_path.is_file())
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["source_pdf"], str(pdf_path))
            self.assertEqual(manifest["page_count"], 2)
            self.assertEqual(manifest["scan_pages"], [2])
            self.assertEqual(len(manifest["pages"]), 2)

            page1, page2 = manifest["pages"]
            self.assertEqual(page1["pdf_page"], 1)
            self.assertIs(page1["is_scan_page"], False)
            self.assertIn(KEY_TEXT, page1["text"])
            self.assertGreaterEqual(page1["char_count"], 40)
            self.assertIsNone(page1["image_path"])

            self.assertEqual(page2["pdf_page"], 2)
            self.assertIs(page2["is_scan_page"], True)
            self.assertEqual(page2["image_path"], "pages/page-002.png")

            png_path = out_dir / page2["image_path"]
            self.assertTrue(png_path.is_file())
            data = png_path.read_bytes()
            self.assertTrue(data.startswith(PNG_HEADER))
            self.assertGreater(len(data), len(PNG_HEADER))

    def test_render_all_exports_every_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pdf_path = tmp_path / "standard.pdf"
            out_dir = tmp_path / "out"
            make_mixed_pdf(pdf_path)

            result = run_cli(
                str(pdf_path), "--out", str(out_dir), "--dpi", "72", "--render-all"
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads(result.stdout)
            self.assertEqual(summary["scan_pages"], [2])
            self.assertEqual(
                summary["rendered_images"],
                ["pages/page-001.png", "pages/page-002.png"],
            )
            manifest = json.loads(
                (out_dir / "manifest.json").read_text(encoding="utf-8")
            )
            for page in manifest["pages"]:
                self.assertIsNotNone(page["image_path"])
                data = (out_dir / page["image_path"]).read_bytes()
                self.assertTrue(data.startswith(PNG_HEADER))
                self.assertGreater(len(data), len(PNG_HEADER))

    def test_missing_pdf_exits_nonzero_with_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            result = run_cli(
                str(tmp_path / "does-not-exist.pdf"),
                "--out",
                str(tmp_path / "out"),
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr.strip())

    def test_invalid_pdf_exits_nonzero_with_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bad_pdf = tmp_path / "bad.pdf"
            bad_pdf.write_bytes(b"this is not a pdf at all")
            result = run_cli(str(bad_pdf), "--out", str(tmp_path / "out"))
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr.strip())


if __name__ == "__main__":
    unittest.main()
