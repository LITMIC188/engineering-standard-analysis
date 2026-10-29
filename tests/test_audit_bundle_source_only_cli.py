"""Public CLI contract for semantic applicability of Chinese source-only articles."""

from __future__ import annotations

import json
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests import test_audit_bundle_cli as audit_bundle_fixtures
from tests import test_review_vault_cli as review_vault_fixtures

ROOT = Path(__file__).resolve().parents[1]


class AuditBundleSourceOnlyCliTests(unittest.TestCase):
    def test_rebuilding_articles_under_new_stage_id_preserves_item_content_hashes(self) -> None:
        helper = audit_bundle_fixtures.AuditBundleCliTests()
        with tempfile.TemporaryDirectory(prefix="esa-audit-source-only-rebuilt-articles-") as temporary:
            root = Path(temporary).resolve()
            manifest, articles, requirements, sampling = helper.prepare_bundle_inputs(
                root, second_item=True, applicability_value="applicable"
            )
            article_record = json.loads(articles.read_text(encoding="utf-8"))
            inputs = {item["role"]: Path(item["path"]) for item in article_record["inputs"]}
            article_report = json.loads((articles.parent / "translation-report.json").read_text(encoding="utf-8"))
            expected_ids = [row["block_id"] for row in article_report["blocks"]]
            rebuilt_stage_id = "articles-source-only-rebuilt-run"
            rebuilt_request = root / "articles-rebuilt-request.json"
            rebuilt_request.write_text(json.dumps({
                "schema_version": "1.0",
                "manifest_path": str(manifest),
                "stage_id": rebuilt_stage_id,
                "candidate_stage_manifest_path": str(inputs["candidate_stage_manifest"]),
                "source_advance_manifest_path": str(inputs["source_advance_manifest"]),
                "translation_stage_manifest_paths": [],
                "expected_block_ids": expected_ids,
                "allow_controlled_test": True,
            }), encoding="utf-8")
            rebuilt = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "draft_articles.py"),
                "build", "--request", str(rebuilt_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(rebuilt.returncode, 0, rebuilt.stdout + rebuilt.stderr)
            rebuilt_articles = manifest.parent / "workflow-stages" / rebuilt_stage_id / "stage-manifest.json"

            def render_bundle(stage_id: str, article_stage: Path) -> dict[str, object]:
                request = root / f"{stage_id}-request.json"
                request.write_text(json.dumps({
                    "schema_version": "1.0",
                    "manifest_path": str(manifest),
                    "stage_id": stage_id,
                    "articles_stage_manifest_path": str(article_stage),
                    "requirements_stage_manifest_paths": [str(requirements)],
                    "sampling_stage_manifest_path": str(sampling),
                    "allow_controlled_test": True,
                }), encoding="utf-8")
                rendered = helper.invoke("render", "--request", str(request))
                self.assertEqual(rendered.returncode, 0, rendered.stdout + rendered.stderr)
                return json.loads((manifest.parent / "workflow-stages" / stage_id / "bundle-manifest.json").read_text(
                    encoding="utf-8"))

            original_bundle = render_bundle("bundle-source-only-original-run", articles)
            rebuilt_bundle = render_bundle("bundle-source-only-rebuilt-run", rebuilt_articles)
            original_package = original_bundle["packages"][0]
            rebuilt_package = rebuilt_bundle["packages"][0]
            original_items = {item["item_id"]: item["content_sha256"] for item in original_package["items"]}
            rebuilt_items = {item["item_id"]: item["content_sha256"] for item in rebuilt_package["items"]}
            self.assertEqual(original_items, rebuilt_items,
                "rebuilding identical source-only articles under a new stage ID must preserve item content hashes")
            self.assertNotEqual(original_package["package_version"], rebuilt_package["package_version"],
                "the package version may still reflect the rebuilt stage evidence")

    def test_unknown_chinese_language_tag_does_not_make_semantic_scope_not_applicable(self) -> None:
        helper = audit_bundle_fixtures.AuditBundleCliTests()
        with tempfile.TemporaryDirectory(prefix="esa-audit-unknown-zh-language-") as temporary:
            root = Path(temporary).resolve()
            from tests.workflow_fixtures import prepare_ready_source

            manifest, candidate, advance, _ = prepare_ready_source(root, source_lang="zh-nonsense")
            review = manifest.parent / "source-stages" / "review-001" / "stage-manifest.json"
            ready_ids = json.loads((advance.parent / "draft-input.json").read_text(encoding="utf-8"))["ready_for_draft"]
            draft_request = root / "unknown-zh-articles-request.json"
            draft_request.write_text(json.dumps({
                "schema_version": "1.0",
                "manifest_path": str(manifest),
                "stage_id": "articles-unknown-zh-language-tag",
                "candidate_stage_manifest_path": str(candidate),
                "source_advance_manifest_path": str(advance),
                "translation_stage_manifest_paths": [],
                "expected_block_ids": ready_ids,
                "allow_controlled_test": True,
            }), encoding="utf-8")
            built = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "draft_articles.py"),
                "build", "--request", str(draft_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            articles = manifest.parent / "workflow-stages" / "articles-unknown-zh-language-tag" / "stage-manifest.json"
            article_report = json.loads((articles.parent / "translation-report.json").read_text(encoding="utf-8"))
            self.assertFalse(article_report["translation_required"])
            self.assertTrue(all(row["translation_status"] == "not_required" for row in article_report["blocks"]))

            source_inputs = (manifest, candidate, review, articles)
            manifest, articles, requirements, sampling = helper.prepare_bundle_inputs(root,
                applicability_value="applicable", source_inputs=source_inputs, source_advance_path=advance)
            bundle_request = root / "unknown-zh-bundle-request.json"
            bundle_request.write_text(json.dumps({
                "schema_version": "1.0",
                "manifest_path": str(manifest),
                "stage_id": "bundle-unknown-zh-semantic-not-executed",
                "articles_stage_manifest_path": str(articles),
                "requirements_stage_manifest_paths": [str(requirements)],
                "sampling_stage_manifest_path": str(sampling),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            rendered = helper.invoke("render", "--request", str(bundle_request))
            self.assertEqual(rendered.returncode, 0, rendered.stdout + rendered.stderr)
            stage = manifest.parent / "workflow-stages" / "bundle-unknown-zh-semantic-not-executed"
            bundle = json.loads((stage / "bundle-manifest.json").read_text(encoding="utf-8"))
            package = bundle["packages"][0]
            self.assertEqual(bundle["optional_checks"]["semantic"], "not_executed")
            self.assertEqual(package["semantic_status"], "not_executed")
            self.assertNotIn("semantic_applicability_basis", package)
            self.assertTrue(any(item["type"] == "semantic_not_executed" for item in package["exceptions"]))

    def test_chinese_source_only_scope_marks_semantic_review_not_applicable(self) -> None:
        helper = audit_bundle_fixtures.AuditBundleCliTests()
        with tempfile.TemporaryDirectory(prefix="esa-audit-source-only-") as temporary:
            root = Path(temporary).resolve()
            manifest, articles, requirements, sampling = helper.prepare_bundle_inputs(
                root, applicability_value="applicable"
            )
            article_record = json.loads(articles.read_text(encoding="utf-8"))
            report_path = next(articles.parent / output["path"] for output in article_record["outputs"]
                               if output["path"] == "translation-report.json")
            article_data = json.loads(report_path.read_text(encoding="utf-8"))
            candidate_path = Path(next(item["path"] for item in article_record["inputs"]
                                       if item["role"] == "candidate_stage_manifest"))
            candidate_data = json.loads((candidate_path.parent / "candidates.json").read_text(encoding="utf-8"))
            candidate_blocks = {block["block_id"]: block for block in candidate_data["blocks"]}
            self.assertEqual({candidate_blocks[row["block_id"]]["source_lang"] for row in article_data["blocks"]}, {"zh"})
            self.assertFalse(article_data["translation_required"])
            self.assertTrue(all(row["translation_status"] == "not_required" for row in article_data["blocks"]))
            request = root / "bundle-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0",
                "manifest_path": str(manifest),
                "stage_id": "bundle-source-only",
                "articles_stage_manifest_path": str(articles),
                "requirements_stage_manifest_paths": [str(requirements)],
                "sampling_stage_manifest_path": str(sampling),
                "allow_controlled_test": True,
            }), encoding="utf-8")

            result = helper.invoke("render", "--request", str(request))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            stage = manifest.parent / "workflow-stages" / "bundle-source-only"
            bundle = json.loads((stage / "bundle-manifest.json").read_text(encoding="utf-8"))
            package = bundle["packages"][0]
            article_report_hash = next(item["sha256"] for item in article_record["outputs"]
                                       if item["path"] == "translation-report.json")
            basis = package["semantic_applicability_basis"]

            self.assertEqual(bundle["optional_checks"]["semantic"], "not_applicable_source_only")
            self.assertEqual(package["semantic_status"], "not_applicable_source_only")
            self.assertEqual(basis["articles_stage_manifest_path"], str(articles.resolve()))
            self.assertEqual(basis["articles_stage_manifest_sha256"], article_record["manifest_sha256"])
            self.assertEqual(basis["articles_report_sha256"], article_report_hash)
            self.assertEqual(basis["articles_scope_block_ids"], sorted(block["block_id"] for block in article_data["blocks"]))
            self.assertEqual(basis["source_langs"], ["zh"])
            self.assertFalse(basis["translation_required"])
            self.assertEqual(basis["translation_status"], "not_required")
            self.assertFalse(any(item["type"] == "semantic_not_executed" for item in package["exceptions"]))
            self.assertFalse(any(item["type"].startswith("semantic_") for item in package["exceptions"]))
            self.assertTrue(any(item["type"] == "reference_not_executed" for item in package["exceptions"]))
            semantic_check = next(item for item in package["items"][0]["content"]["related_checks"]
                                  if item["kind"] == "semantic")
            self.assertEqual(semantic_check["status"], "not_applicable_source_only")
            self.assertNotIn("articles_stage_manifest_path", semantic_check["applicability_basis"])
            self.assertNotIn("articles_stage_manifest_sha256", semantic_check["applicability_basis"])
            self.assertNotIn("articles_report_sha256", semantic_check["applicability_basis"])
            item_blocks = sorted(block["block_id"] for block in package["items"][0]["content"]["source_blocks"])
            self.assertEqual(semantic_check["applicability_basis"]["scope_block_ids"], item_blocks)
            self.assertEqual(semantic_check["applicability_basis"]["articles_scope_block_ids"], item_blocks)
            self.assertEqual(semantic_check["applicability_basis"]["source_langs"], ["zh"])
            self.assertEqual(package["semantic_applicability_basis"]["articles_stage_manifest_path"], str(articles.resolve()))
            self.assertEqual(package["semantic_applicability_basis"]["articles_stage_manifest_sha256"],
                             article_record["manifest_sha256"])
            package_blocks = sorted({span["block_id"] for requirement in package["items"][0]["content"]["requirements"]
                                     for span in requirement["source_spans"]})
            self.assertEqual(package["semantic_applicability_basis"]["scope_block_ids"], package_blocks)
            identity = json.loads((stage / "identity-map.json").read_text(encoding="utf-8"))
            self.assertEqual(identity["packages"][0]["semantic_applicability_basis"], basis)
            self.assertEqual(identity["packages"][0]["semantic_status"], "not_applicable_source_only")
            self.assertFalse(bundle["professional_approval"])
            self.assertEqual(package["professional_review_status"], "pending")
            self.assertEqual(package["review_status"], "pending")
            self.assertEqual(package["items"][0]["content"]["requirements"][0]["applicability"], "applicable")

    def test_foreign_language_articles_without_semantic_report_remain_not_executed(self) -> None:
        helper = audit_bundle_fixtures.AuditBundleCliTests()
        with tempfile.TemporaryDirectory(prefix="esa-audit-foreign-semantic-") as temporary:
            root = Path(temporary).resolve()
            from tests.workflow_fixtures import import_controlled_translation, prepare_ready_source

            manifest, candidate, advance, candidate_data = prepare_ready_source(root, source_lang="en")
            review = manifest.parent / "source-stages" / "review-001" / "stage-manifest.json"
            translations = [import_controlled_translation(root, manifest, candidate, advance, block,
                block["original_text"], suffix=f"audit-foreign-{index}")
                for index, block in enumerate(candidate_data["blocks"])]
            draft_request = root / "english-articles-request.json"
            ready_ids = json.loads((advance.parent / "draft-input.json").read_text(encoding="utf-8"))["ready_for_draft"]
            draft_request.write_text(json.dumps({
                "schema_version": "1.0",
                "manifest_path": str(manifest),
                "stage_id": "articles-english-source-only-negative",
                "candidate_stage_manifest_path": str(candidate),
                "source_advance_manifest_path": str(advance),
                "translation_stage_manifest_paths": [str(path) for path in translations],
                "expected_block_ids": ready_ids,
                "allow_controlled_test": True,
            }), encoding="utf-8")
            built = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "draft_articles.py"),
                "build", "--request", str(draft_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            articles = manifest.parent / "workflow-stages" / "articles-english-source-only-negative" / "stage-manifest.json"
            article_report = json.loads((articles.parent / "translation-report.json").read_text(encoding="utf-8"))
            self.assertTrue(article_report["translation_required"])
            self.assertTrue(all(row["translation_status"] != "not_required" for row in article_report["blocks"]))

            source_inputs = (manifest, candidate, review, articles)
            manifest, articles, requirements, sampling = helper.prepare_bundle_inputs(root,
                applicability_value="applicable", source_inputs=source_inputs, source_advance_path=advance)
            bundle_request = root / "foreign-bundle-request.json"
            bundle_request.write_text(json.dumps({
                "schema_version": "1.0",
                "manifest_path": str(manifest),
                "stage_id": "bundle-english-semantic-not-executed",
                "articles_stage_manifest_path": str(articles),
                "requirements_stage_manifest_paths": [str(requirements)],
                "sampling_stage_manifest_path": str(sampling),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            rendered = helper.invoke("render", "--request", str(bundle_request))
            self.assertEqual(rendered.returncode, 0, rendered.stdout + rendered.stderr)
            stage = manifest.parent / "workflow-stages" / "bundle-english-semantic-not-executed"
            bundle = json.loads((stage / "bundle-manifest.json").read_text(encoding="utf-8"))
            package = bundle["packages"][0]
            self.assertEqual(bundle["optional_checks"]["semantic"], "not_executed")
            self.assertEqual(bundle["optional_checks"]["reference"], "not_executed")
            self.assertEqual(package["semantic_status"], "not_executed")
            self.assertNotIn("semantic_applicability_basis", package)
            self.assertTrue(any(item["type"] == "semantic_not_executed" for item in package["exceptions"]))
            self.assertTrue(any(item["type"] == "reference_not_executed" for item in package["exceptions"]))
            semantic_check = next(item for item in package["items"][0]["content"]["related_checks"]
                                  if item["kind"] == "semantic")
            self.assertEqual(semantic_check["status"], "not_executed")
            self.assertNotIn("applicability_basis", semantic_check)

    def test_review_plan_rejects_resigned_source_only_applicability_basis_tampering(self) -> None:
        review_helper = review_vault_fixtures.ReviewVaultCliTests()
        with tempfile.TemporaryDirectory(prefix="esa-audit-source-only-tamper-") as temporary:
            root = Path(temporary).resolve()
            manifest, bundle_stage, policy_path, review_root = review_helper.prepare_bundle(root)
            stage_dir = bundle_stage.parent
            bundle = json.loads((stage_dir / "bundle-manifest.json").read_text(encoding="utf-8"))
            identity = json.loads((stage_dir / "identity-map.json").read_text(encoding="utf-8"))
            self.assertEqual(bundle["optional_checks"]["semantic"], "not_applicable_source_only")
            basis = bundle["packages"][0]["semantic_applicability_basis"]
            forged_basis = {**basis, "articles_report_sha256": "0" * 64,
                            "scope_block_ids": ["forged-source-scope"]}
            bundle["packages"][0]["semantic_applicability_basis"] = forged_basis
            identity["packages"][0]["semantic_applicability_basis"] = dict(forged_basis)
            review_helper.resign_stage_output(bundle_stage, "bundle-manifest.json", bundle)
            review_helper.resign_stage_output(bundle_stage, "identity-map.json", identity)

            request = review_helper.review_request(root, manifest, bundle_stage, policy_path, review_root,
                stage_id="review-plan-rejects-source-only-tamper")
            result = review_helper.invoke("plan", "--request", str(request))
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["code"], "bundle_recomputation_mismatch")

    def test_pending_professional_chinese_scope_can_be_semantic_not_applicable(self) -> None:
        helper = audit_bundle_fixtures.AuditBundleCliTests()
        with tempfile.TemporaryDirectory(prefix="esa-audit-professional-source-only-") as temporary:
            root = Path(temporary).resolve()
            from tests import test_source_advance_cli as source_advance_fixtures
            from tests import test_source_review_cli as source_review_fixtures
            from tests.test_sampling_cli import SamplingCliTests

            manifest, candidate, initial_review, _ = SamplingCliTests().prepare_chinese_articles(root)
            candidate_data = json.loads((candidate.parent / "candidates.json").read_text(encoding="utf-8"))
            pending_block = candidate_data["blocks"][0]
            review_helper = source_review_fixtures.SourceReviewCliTests()
            inventory = review_helper.make_inventory(candidate_data["source"]["sha256"], candidate_data,
                omit_annex=True, explicit_empty=True)
            risk_map = {"schema_version": "1.0", "source_sha256": candidate_data["source"]["sha256"],
                "blocks": [{"block_id": block["block_id"],
                    "risk_tier": "safety_critical" if block["block_id"] == pending_block["block_id"] else "ordinary",
                    "rationale": "The pending Chinese source block is routed for professional review."}
                    for block in candidate_data["blocks"]]}
            pending_review_root = root / "pending-review"
            pending_review_root.mkdir()
            _, pending_review_dir = review_helper.run_review(pending_review_root, "review-pending-source-only",
                manifest, candidate, candidate_data, expected=inventory, risk_map=risk_map)
            pending_review = pending_review_dir / "stage-manifest.json"
            advance_helper = source_advance_fixtures.SourceAdvanceCliTests()
            pending_advance_dir, advance_result = advance_helper.advance(root, manifest, candidate, pending_review,
                stage_id="advance-pending-source-only", allow_controlled_test=True)
            pending_advance = pending_advance_dir / "stage-manifest.json"
            ready_ids = advance_result["ready_for_draft"]
            self.assertTrue(ready_ids)
            self.assertNotIn(pending_block["block_id"], ready_ids)

            articles_request = root / "articles-ready-only-request.json"
            articles_request.write_text(json.dumps({
                "schema_version": "1.0",
                "manifest_path": str(manifest),
                "stage_id": "articles-ready-only-source-only",
                "candidate_stage_manifest_path": str(candidate),
                "source_advance_manifest_path": str(pending_advance),
                "translation_stage_manifest_paths": [],
                "expected_block_ids": ready_ids,
                "allow_controlled_test": True,
            }), encoding="utf-8")
            built = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "draft_articles.py"),
                "build", "--request", str(articles_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            articles = manifest.parent / "workflow-stages" / "articles-ready-only-source-only" / "stage-manifest.json"
            article_report = json.loads((articles.parent / "translation-report.json").read_text(encoding="utf-8"))
            self.assertEqual({row["block_id"] for row in article_report["blocks"]}, set(ready_ids))
            self.assertTrue(all(row["translation_status"] == "not_required" for row in article_report["blocks"]))

            source_inputs = (manifest, candidate, pending_review, articles)
            manifest, articles, requirements, sampling = helper.prepare_bundle_inputs(root, "-professional-pending",
                source_inputs=source_inputs, source_mode="pending_review", source_advance_path=pending_advance,
                applicability_value="applicable")
            bundle_request = root / "pending-professional-bundle-request.json"
            bundle_request.write_text(json.dumps({
                "schema_version": "1.0",
                "manifest_path": str(manifest),
                "stage_id": "bundle-pending-professional-source-only",
                "articles_stage_manifest_path": str(articles),
                "requirements_stage_manifest_paths": [str(requirements)],
                "sampling_stage_manifest_path": str(sampling),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            rendered = helper.invoke("render", "--request", str(bundle_request))
            self.assertEqual(rendered.returncode, 0, rendered.stdout + rendered.stderr)
            stage = manifest.parent / "workflow-stages" / "bundle-pending-professional-source-only"
            bundle = json.loads((stage / "bundle-manifest.json").read_text(encoding="utf-8"))
            package = bundle["packages"][0]
            requirement = json.loads((requirements.parent / "requirements.json").read_text(encoding="utf-8"))["requirements"][0]
            self.assertEqual(requirement["source_status"], "source_pending_review")
            self.assertEqual(bundle["optional_checks"]["semantic"], "not_applicable_source_only")
            self.assertEqual(bundle["optional_checks"]["reference"], "not_executed")
            self.assertEqual(package["semantic_status"], "not_applicable_source_only")
            self.assertEqual(package["semantic_applicability_basis"]["articles_scope_block_ids"], sorted(ready_ids))
            self.assertNotIn(pending_block["block_id"], package["semantic_applicability_basis"]["articles_scope_block_ids"])
            self.assertEqual(package["semantic_applicability_basis"]["source_langs"], ["zh"])
            self.assertEqual(package["semantic_applicability_basis"]["scope_block_ids"], [pending_block["block_id"]])
            basis_blocks = package["semantic_applicability_basis"]["professional_source_only_blocks"]
            self.assertEqual(package["semantic_applicability_basis"]["professional_source_only_block_ids"],
                             [pending_block["block_id"]])
            self.assertEqual(basis_blocks, [{
                "block_id": pending_block["block_id"],
                "source_mode": "pending_review",
                "source_lang": "zh",
                "source_lang_sha256": hashlib.sha256(b"zh").hexdigest(),
                "source_content_sha256": hashlib.sha256(pending_block["original_text"].encode("utf-8")).hexdigest(),
            }])
            self.assertTrue(any(item["type"] == "source_pending_review" and item["status"] == "open"
                                for item in package["exceptions"]))
            self.assertFalse(any(item["type"] == "semantic_not_executed" for item in package["exceptions"]))
            self.assertTrue(any(item["type"] == "reference_not_executed" for item in package["exceptions"]))
            semantic_check = next(item for item in package["items"][0]["content"]["related_checks"]
                                  if item["kind"] == "semantic")
            self.assertEqual(semantic_check["status"], "not_applicable_source_only")
            self.assertEqual(semantic_check["applicability_basis"]["scope_block_ids"], [pending_block["block_id"]])
            self.assertEqual(semantic_check["applicability_basis"]["professional_source_only_block_ids"],
                             [pending_block["block_id"]])
            self.assertFalse(bundle["professional_approval"])
            self.assertEqual(package["professional_review_status"], "pending")


if __name__ == "__main__":
    unittest.main()
