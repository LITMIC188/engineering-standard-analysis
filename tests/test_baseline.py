"""V3 极简工程基线冒烟测试（#31）。

仅使用标准库 unittest，检查 V3 基线骨架文件存在且可按 UTF-8 读取。
具体工具（#32/#33/#34）与 SKILL.md/README.md 完整重写（#35）不在本阶段范围。
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestBaseline(unittest.TestCase):
    def test_glossary_exists_and_reads_utf8(self):
        path = ROOT / "GLOSSARY.md"
        self.assertTrue(path.is_file(), "GLOSSARY.md 不存在")
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.strip(), "GLOSSARY.md 为空")

    def test_adr_exists_and_reads_utf8(self):
        path = ROOT / "docs" / "adr" / "0001-slim-v3-architecture.md"
        self.assertTrue(path.is_file(), "docs/adr/0001-slim-v3-architecture.md 不存在")
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.strip(), "ADR-0001 为空")

    def test_scripts_dir_exists(self):
        self.assertTrue((ROOT / "scripts").is_dir(), "scripts/ 目录不存在")


if __name__ == "__main__":
    unittest.main()
