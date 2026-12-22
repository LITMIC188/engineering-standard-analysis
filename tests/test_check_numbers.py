"""check_numbers.py 外部行为 CLI 接缝测试（V3-03，#33）。

标准库 unittest + subprocess 调用
``sys.executable -X utf8 scripts/check_numbers.py ...``，
只断言外部行为：退出码、stdout JSON 报告、--out 文件与 stderr。
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "check_numbers.py"


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPT), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class TestCheckNumbersCli(unittest.TestCase):
    def write_input(self, directory, payload, name="pairs.json"):
        path = Path(directory) / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def run_pairs(self, payload, *extra_args):
        with tempfile.TemporaryDirectory() as tmp:
            input_path = self.write_input(tmp, payload)
            result = run_cli(str(input_path), *extra_args)
        report = json.loads(result.stdout) if result.stdout.strip() else None
        return result, report

    def test_help_exits_zero_and_shows_usage(self):
        result = run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("input_json", result.stdout)
        self.assertIn("--strict", result.stdout)
        self.assertIn("--out", result.stdout)

    def test_positive_pairs_have_zero_warnings(self):
        pairs = [
            {
                "id": "5.2",
                "pdf_page": 12,
                "section": "耐压",
                "source": "The working pressure shall be <= 15 MPa and the burst "
                          "pressure >= 22.5 MPa.",
                "target": "工作压力应 ≤ 15 MPa，爆破压力应 ≥ 22.5 MPa。",
            },
            {
                "id": "6.1",
                "pdf_page": 15,
                "section": "温度",
                "source": "Operating temperature: -20 °C to +60 °C, "
                          "storage at 25 ℃.",
                "target": "工作温度：-20℃ 至 +60℃，储存温度 25 °C。",
            },
            {
                "id": "7.3",
                "pdf_page": 18,
                "source": "Flow rate 5 L/min ±5%, leakage <= 1.5e-3 mL/min.",
                "target": "流量 5 L/min，偏差 ±5%，泄漏量 ≤ 1.5×10^-3 mL/min。",
            },
            {
                "id": "7.4",
                "pdf_page": 18,
                "source": "Resolution 1.5 × 10⁻³ mm, repeatability ±0.02 mm.",
                "target": "分辨率 1.5e-3 mm，重复性 ±0.02 mm。",
            },
            {
                "id": "8.1",
                "pdf_page": 21,
                "source": "Supply 230 V, 50 Hz; current 10 mA at 3.3 kV; "
                          "resistance 10 kΩ.",
                "target": "供电 230 V、50 Hz；3.3 kV 时电流 10 mA；电阻 10 kΩ。",
            },
            {
                "id": "9.2",
                "pdf_page": 24,
                "source": "Torque 12 N·m, mass 2.5 kg, length 10 mm and 10 mm, "
                          "gap 5 µm.",
                "target": "扭矩 12 N·m，质量 2.5 kg，长度 10 mm 与 10 mm，"
                          "间隙 5 μm。",
            },
        ]
        result, report = self.run_pairs({"pairs": pairs})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertEqual(report["checked_pairs"], len(pairs))
        self.assertEqual(report["warning_count"], 0, report["warnings"])
        self.assertEqual(report["warnings"], [])

    def test_top_level_list_input_is_accepted(self):
        result, report = self.run_pairs(
            [{"id": "1.1", "pdf_page": 1,
              "source": "Pressure 15 MPa.", "target": "压力 15 MPa。"}]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["checked_pairs"], 1)
        self.assertEqual(report["warning_count"], 0)

    def assert_warning_located(self, report, pair_id, pdf_page, category):
        matches = [
            warning for warning in report["warnings"]
            if warning["id"] == pair_id
            and warning["pdf_page"] == pdf_page
            and warning["category"] == category
        ]
        self.assertTrue(
            matches,
            f"未检出 id={pair_id} pdf_page={pdf_page} category={category} "
            f"的告警，实际告警：{report['warnings']}",
        )
        for warning in matches:
            self.assertIn("section", warning)
            self.assertIn("message", warning)
            self.assertIn("source_tokens", warning)
            self.assertIn("target_tokens", warning)

    def test_negative_cases_are_all_detected_with_location(self):
        pairs = [
            # 1. 数值变更
            {"id": "neg-number", "pdf_page": 31, "section": "耐压",
             "source": "Pressure shall not exceed 15 MPa.",
             "target": "压力不得超过 1.5 MPa。"},
            # 2a. 单位量级不一致
            {"id": "neg-unit-kpa", "pdf_page": 32,
             "source": "Pressure shall not exceed 15 MPa.",
             "target": "压力不得超过 15 kPa。"},
            # 2b. 单位大小写不一致
            {"id": "neg-unit-mpa", "pdf_page": 33,
             "source": "Pressure shall not exceed 15 MPa.",
             "target": "压力不得超过 15 mPa。"},
            # 3a. 负号遗漏
            {"id": "neg-sign-minus", "pdf_page": 34,
             "source": "Minimum temperature -20 °C.",
             "target": "最低温度 20 °C。"},
            # 3b. ± 遗漏
            {"id": "neg-sign-plusminus", "pdf_page": 35,
             "source": "Tolerance ±5%.",
             "target": "公差 5%。"},
            # 4a. 比较符变化 <= -> <
            {"id": "neg-comparator-le", "pdf_page": 36,
             "source": "Pressure <= 15 MPa.",
             "target": "压力 < 15 MPa。"},
            # 4b. 比较符变化 ≥ -> >
            {"id": "neg-comparator-ge", "pdf_page": 37,
             "source": "Force ≥ 100 N.",
             "target": "力 > 100 N。"},
            # 5. 重复数值漏译
            {"id": "neg-duplicate", "pdf_page": 38,
             "source": "Two holes of 10 mm and 10 mm.",
             "target": "一个 10 mm 的孔。"},
        ]
        result, report = self.run_pairs({"pairs": pairs})
        # 默认模式：有告警仍返回 0，报告 ok=False。
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(report["ok"])
        self.assertEqual(report["checked_pairs"], len(pairs))
        self.assertGreaterEqual(report["warning_count"], len(pairs))

        self.assert_warning_located(report, "neg-number", 31, "number")
        self.assert_warning_located(report, "neg-unit-kpa", 32, "unit")
        self.assert_warning_located(report, "neg-unit-mpa", 33, "unit")
        self.assert_warning_located(report, "neg-sign-minus", 34, "sign")
        self.assert_warning_located(report, "neg-sign-plusminus", 35, "sign")
        self.assert_warning_located(report, "neg-comparator-le", 36, "comparator")
        self.assert_warning_located(report, "neg-comparator-ge", 37, "comparator")
        self.assert_warning_located(report, "neg-duplicate", 38, "number")

        # 每条负例都必须被检出，不允许静默吞掉任何一条。
        warned_ids = {warning["id"] for warning in report["warnings"]}
        self.assertEqual(warned_ids, {pair["id"] for pair in pairs})

    def test_out_writes_utf8_report_file(self):
        pairs = [{"id": "5.2", "pdf_page": 12, "section": "耐压",
                  "source": "Pressure <= 15 MPa.", "target": "压力 ≤ 15 MPa。"}]
        with tempfile.TemporaryDirectory() as tmp:
            input_path = self.write_input(tmp, {"pairs": pairs})
            out_path = Path(tmp) / "report.json"
            result = run_cli(str(input_path), "--out", str(out_path))
            self.assertEqual(result.returncode, 0, result.stderr)
            file_report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(file_report, json.loads(result.stdout))
        self.assertEqual(file_report["warning_count"], 0)

    def test_strict_returns_nonzero_when_warnings_exist(self):
        pairs = [{"id": "neg", "pdf_page": 9,
                  "source": "Pressure 15 MPa.", "target": "压力 1.5 MPa。"}]
        result, report = self.run_pairs({"pairs": pairs}, "--strict")
        self.assertNotEqual(result.returncode, 0)
        self.assertGreater(report["warning_count"], 0)

        clean = [{"id": "ok", "pdf_page": 9,
                  "source": "Pressure 15 MPa.", "target": "压力 15 MPa。"}]
        result, report = self.run_pairs({"pairs": clean}, "--strict")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["warning_count"], 0)

    def test_missing_input_file_exits_nonzero_with_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_cli(str(Path(tmp) / "does-not-exist.json"))
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr.strip())

    def test_invalid_json_exits_nonzero_with_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_path = Path(tmp) / "bad.json"
            bad_path.write_text("{not json", encoding="utf-8")
            result = run_cli(str(bad_path))
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr.strip())

    def test_missing_source_or_target_exits_nonzero_with_stderr(self):
        for record in (
            {"id": "x", "pdf_page": 1, "target": "压力 15 MPa。"},
            {"id": "x", "pdf_page": 1, "source": "Pressure 15 MPa."},
        ):
            with self.subTest(record=record):
                result, _ = self.run_pairs({"pairs": [record]})
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr.strip())


if __name__ == "__main__":
    unittest.main()
