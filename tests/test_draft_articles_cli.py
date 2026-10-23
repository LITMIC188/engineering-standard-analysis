"""CLI-level draft article behavior over real source and #6 stages."""

from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "draft_articles.py"


class DraftArticlesCliTests(unittest.TestCase):
    def invoke(self, request: Path, expected: int) -> tuple[subprocess.CompletedProcess[str], dict]:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join([env.get("PYTHONPATH", ""), str(ROOT / "scripts")]).strip(os.pathsep)
        result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "build", "--request", str(request)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        evidence_dir = os.environ.get("ESA_TEST_EVIDENCE_DIR")
        if evidence_dir:
            with (Path(evidence_dir) / "cli-observations.log").open("a", encoding="utf-8") as stream:
                stream.write(f"PHASE: {os.environ.get('ESA_TEST_RUN_PHASE', 'verification')}\n")
                stream.write(f"CASE: {os.environ.get('ESA_TEST_CASE', 'unspecified')}\n")
                stream.write(f"COMMAND: {sys.executable} -X utf8 scripts/draft_articles.py build --request {request}\n")
                stream.write(f"EXIT: {result.returncode}\nSTDOUT:\n{result.stdout}STDERR:\n{result.stderr}\n")
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result, json.loads(result.stdout)

    def prepare(self, root: Path) -> tuple[Path, Path, Path, dict]:
        from tests.workflow_fixtures import prepare_ready_source
        return prepare_ready_source(root)

    def request(self, root: Path, manifest: Path, candidate: Path, advance: Path,
                ids: list[str], *, translations: list[str] | None = None) -> Path:
        value = {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "articles-001",
            "candidate_stage_manifest_path": str(candidate), "source_advance_manifest_path": str(advance),
            "translation_stage_manifest_paths": translations or [], "expected_block_ids": ids,
            "allow_controlled_test": True}
        path = root / "articles-request.json"
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def test_missing_translation_blocks_render_as_incomplete_with_explicit_placeholders(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, advance, candidate = self.prepare(root)
            ids = [block["block_id"] for block in candidate["blocks"]]
            registered = json.loads(manifest.read_text(encoding="utf-8"))
            source_path = Path(registered["source_pdf"])
            source_hash_before = hashlib.sha256(source_path.read_bytes()).hexdigest()
            request = self.request(root, manifest, candidate_manifest, advance, ids)
            _, response = self.invoke(request, 0)
            self.assertEqual(response["counts"]["missing_translations"], len(ids))
            output = manifest.parent / "workflow-stages" / "articles-001"
            report = json.loads((output / "translation-report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "incomplete")
            self.assertEqual(report["missing_block_ids"], ids)
            zh = (output / "zh.md").read_text(encoding="utf-8")
            self.assertIn("INCOMPLETE", zh)
            self.assertIn("TRANSLATION MISSING", zh)
            self.assertNotIn('"human_reviewed": true', (output / "translation-report.json").read_text(encoding="utf-8"))
            self.assertEqual(hashlib.sha256(source_path.read_bytes()).hexdigest(), source_hash_before)

    def test_expected_ids_must_equal_the_full_current_ready_scope(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, advance, candidate = self.prepare(root)
            ids = [block["block_id"] for block in candidate["blocks"]]
            request = self.request(root, manifest, candidate_manifest, advance, ids[:-1])
            _, response = self.invoke(request, 3)
            self.assertEqual(response["code"], "source_scope_mismatch")
            self.assertFalse((manifest.parent / "workflow-stages" / "articles-001").exists())

    def test_validated_translation_reports_token_differences_and_stays_unreviewed(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, advance, candidate = self.prepare(root)
            block = candidate["blocks"][0]
            from tests.workflow_fixtures import import_controlled_translation
            translated = import_controlled_translation(root, manifest, candidate_manifest, advance, block,
                                                       "Pressure > 6 BAR; H2; P=6.")
            request = self.request(root, manifest, candidate_manifest, advance, [block["block_id"]],
                                   translations=[str(translated)])
            _, response = self.invoke(request, 0)
            self.assertEqual(response["counts"]["missing_translations"], 0)
            output = manifest.parent / "workflow-stages" / "articles-001"
            report = json.loads((output / "translation-report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "complete")
            difference_kinds = {item["kind"] for item in report["token_differences"]}
            self.assertTrue({"numbers", "units", "comparisons", "formulas", "equations"} <= difference_kinds)
            number_difference = next(item for item in report["token_differences"] if item["kind"] == "numbers")
            self.assertEqual(number_difference["source_tokens"], ["5", "5", "2"])
            self.assertEqual(number_difference["translation_tokens"], ["6", "6", "2"])
            self.assertEqual(report["human_review_status"], "unreviewed")
            self.assertTrue(report["test_only"])
            lineage = report["blocks"][0]["translation_lineage"]
            self.assertEqual(lineage["attempt_id"], "issue8-attempt-001")
            self.assertEqual(lineage["evidence_kind"], "test_only")
            self.assertTrue(lineage["test_only"])
            sys.path.insert(0, str(ROOT / "scripts"))
            from draft_articles import load_articles_stage
            consumed = load_articles_stage(output / "stage-manifest.json", allow_controlled_test=True)
            self.assertEqual(consumed["report"], report)
            self.assertTrue(consumed["test_only"])
            import_stage = json.loads(translated.read_text(encoding="utf-8"))
            result_input = next(item["path"] for item in import_stage["inputs"] if item["role"] == "result")
            Path(result_input).write_bytes(Path(result_input).read_bytes() + b" ")
            _, stale = self.invoke(request, 4)
            self.assertEqual(stale["code"], "stage_input_changed")

    def test_chinese_source_skips_translation_and_marks_translation_not_required(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            from tests.workflow_fixtures import prepare_ready_source
            manifest, candidate_manifest, advance, candidate = prepare_ready_source(root, source_lang="zh-CN")
            ids = [block["block_id"] for block in candidate["blocks"]]
            request = self.request(root, manifest, candidate_manifest, advance, ids)
            self.invoke(request, 0)
            output = manifest.parent / "workflow-stages" / "articles-001"
            report = json.loads((output / "translation-report.json").read_text(encoding="utf-8"))
            source_text = (output / "source.md").read_text(encoding="utf-8")
            zh_text = (output / "zh.md").read_text(encoding="utf-8")
            self.assertFalse(report["translation_required"])
            self.assertEqual(report["status"], "complete")
            self.assertEqual(report["missing_block_ids"], [])
            self.assertEqual(source_text.split("\n\n", 3)[-1], zh_text.split("\n\n", 3)[-1])

    def test_identical_build_request_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, advance, candidate = self.prepare(root)
            ids = [block["block_id"] for block in candidate["blocks"]]
            request = self.request(root, manifest, candidate_manifest, advance, ids)
            self.invoke(request, 0)
            _, repeated = self.invoke(request, 0)
            self.assertEqual(repeated["code"], "idempotent")

    def test_reversed_translation_stage_input_renders_two_pages_in_source_order(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            from tests.workflow_fixtures import import_controlled_translation, prepare_ready_source
            manifest, candidate_manifest, advance, candidate = prepare_ready_source(root, source_pages=[
                ["First-page requirement is 5 bar."], ["Second-page requirement is 10 bar."]])
            self.assertEqual(len(candidate["blocks"]), 2)
            first, second = candidate["blocks"]
            first_stage = import_controlled_translation(root, manifest, candidate_manifest, advance, first,
                                                        "第一块译文是 5 bar。", suffix="first")
            second_stage = import_controlled_translation(root, manifest, candidate_manifest, advance, second,
                                                         "第二块译文是 10 bar。", suffix="second")
            request = self.request(root, manifest, candidate_manifest, advance,
                [second["block_id"], first["block_id"]], translations=[str(second_stage), str(first_stage)])
            self.invoke(request, 0)
            output = manifest.parent / "workflow-stages" / "articles-001"
            zh = (output / "zh.md").read_text(encoding="utf-8")
            bilingual = (output / "bilingual.md").read_text(encoding="utf-8")
            first_anchor = f"<!-- block_id:{first['block_id']} page:1 -->"
            second_anchor = f"<!-- block_id:{second['block_id']} page:2 -->"
            self.assertLess(zh.index(first_anchor), zh.index(second_anchor))
            self.assertLess(bilingual.index(first_anchor), bilingual.index(second_anchor))
            self.assertLess(zh.index("第一块译文是 5 bar。"), zh.index("第二块译文是 10 bar。"))
            self.assertLess(bilingual.index("第一块译文是 5 bar。"), bilingual.index("第二块译文是 10 bar。"))
            self.assertIn(first["original_text"], bilingual)
            self.assertIn(second["original_text"], bilingual)


if __name__ == "__main__":
    unittest.main()
