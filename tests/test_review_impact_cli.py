"""Public CLI contract for conservative review-impact comparison."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.package_review_fixtures import ROOT


CLI = ROOT / "scripts" / "review_impact.py"


class ReviewImpactCliTests(unittest.TestCase):
    def test_changed_item_is_pending_and_unchanged_item_inherits_original_evidence(self) -> None:
        from tests.review_impact_fixtures import create_accepted_two_item_comparison

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            old_items = {item["item_id"]: item for item in paths["old_package"]["items"]}
            new_items = {item["item_id"]: item for item in paths["new_package"]["items"]}
            self.assertEqual(set(old_items), set(new_items))
            changed_id = next(item_id for item_id in old_items
                              if old_items[item_id]["content_sha256"] != new_items[item_id]["content_sha256"])
            unchanged_id = next(item_id for item_id in old_items if item_id != changed_id)
            from tests.review_impact_fixtures import write_compare_request
            request = write_compare_request(paths, stage_id="impact-compare")
            ledger_before = paths["old_ledger"].read_bytes()

            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            expected_names = {"impact-report.json", "inherited-evidence.json", "review-queue.json",
                              "stage-manifest.json"}
            output_paths = [Path(value) for value in output["output_files"]]
            self.assertEqual({path.name for path in output_paths}, expected_names)
            self.assertTrue(all(path.is_file() for path in output_paths))
            docs = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in output_paths}

            queue = docs["review-queue.json"]
            inherited = docs["inherited-evidence.json"]
            report = docs["impact-report.json"]
            self.assertFalse(queue["pending_package"])
            self.assertEqual(queue["pending_item_ids"], [changed_id])
            self.assertEqual([entry["item_id"] for entry in inherited["items"]], [unchanged_id])
            original = paths["old_submission"]
            reference = inherited["items"][0]
            for output_key, source_key in (("original_submission_id", "submission_id"),
                                           ("original_reviewer_id", "reviewer_id"),
                                           ("original_submitted_at", "submitted_at"),
                                           ("original_package_id", "package_id"),
                                           ("original_package_version", "package_version"),
                                           ("original_scope_sha256", "scope_sha256"),
                                           ("original_scope_items", "scope_items"),
                                           ("original_decision", "decision"),
                                           ("approval_evidence", "approval_evidence")):
                self.assertEqual(reference[output_key], original[source_key])
            self.assertEqual(report["cache_impact"]["status"], "unknown")
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)
            self.assertFalse((paths["manifest"].parent / "workflow-stages" / "impact-compare"
                              / "submission.json").exists())

    def test_changed_item_places_explicit_downstream_item_in_review_queue(self) -> None:
        from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-dependency-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            old_items = {item["item_id"]: item for item in paths["old_package"]["items"]}
            new_items = {item["item_id"]: item for item in paths["new_package"]["items"]}
            changed_id = next(item_id for item_id in old_items
                              if old_items[item_id]["content_sha256"] != new_items[item_id]["content_sha256"])
            downstream_id = next(item_id for item_id in old_items if item_id != changed_id)
            self.assertEqual(old_items[downstream_id]["content_sha256"], new_items[downstream_id]["content_sha256"])
            request = write_compare_request(paths, stage_id="impact-dependency-compare",
                dependencies=[{"upstream_item_id": changed_id, "downstream_item_id": downstream_id}])
            ledger_before = paths["old_ledger"].read_bytes()

            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            output_paths = [Path(value) for value in output["output_files"]]
            docs = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in output_paths}
            queue = docs["review-queue.json"]
            self.assertFalse(queue["pending_package"])
            self.assertEqual(queue["pending_item_ids"], sorted([changed_id, downstream_id]))
            self.assertEqual(docs["inherited-evidence.json"]["items"], [])
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)
            self.assertFalse((paths["manifest"].parent / "workflow-stages" / "impact-dependency-compare"
                              / "submission.json").exists())

    def test_incomplete_dependency_map_routes_entire_package_to_review_without_inheritance(self) -> None:
        from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-incomplete-deps-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            request = write_compare_request(paths, stage_id="impact-incomplete-dependencies",
                                            dependency_complete=False)
            request_doc = json.loads(request.read_text(encoding="utf-8"))
            dependency_path = Path(request_doc["dependency_map_path"])
            dependency_doc = json.loads(dependency_path.read_text(encoding="utf-8"))
            self.assertIs(dependency_doc["complete"], False)
            ledger_before = paths["old_ledger"].read_bytes()
            all_new_item_ids = sorted(item["item_id"] for item in paths["new_package"]["items"])

            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            output_paths = [Path(value) for value in output["output_files"]]
            expected_names = {"impact-report.json", "inherited-evidence.json", "review-queue.json",
                              "stage-manifest.json"}
            self.assertEqual({path.name for path in output_paths}, expected_names)
            self.assertTrue(all(path.is_file() for path in output_paths))
            docs = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in output_paths}
            self.assertTrue(docs["review-queue.json"]["pending_package"])
            self.assertEqual(docs["review-queue.json"]["pending_item_ids"], all_new_item_ids)
            self.assertEqual(docs["inherited-evidence.json"]["items"], [])
            self.assertTrue(docs["impact-report.json"]["unknown_dependency_scope"])
            self.assertIn("dependency_scope_incomplete", docs["impact-report.json"]["reason_codes"])
            self.assertEqual(docs["impact-report.json"]["cache_impact"]["status"], "unknown")
            self.assertFalse(docs["impact-report.json"]["cache_impact"]["persistent_invalidation_executed"])
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)

    def test_unverifiable_old_approval_material_routes_entire_package_to_review(self) -> None:
        from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-unverified-old-review-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            # The old submission binds this synthetic approval note by hash. Changing that
            # user-provided evidence makes the historical typed review unreadable/current-invalid.
            evidence_material = paths["approval_evidence_material"]
            evidence_material.write_text("Changed synthetic approval material after submission.\n",
                                         encoding="utf-8")
            request = write_compare_request(paths, stage_id="impact-unverified-old-review")
            ledger_before = paths["old_ledger"].read_bytes()
            all_new_item_ids = sorted(item["item_id"] for item in paths["new_package"]["items"])

            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            output_paths = [Path(value) for value in output["output_files"]]
            expected_names = {"impact-report.json", "inherited-evidence.json", "review-queue.json",
                              "stage-manifest.json"}
            self.assertEqual({path.name for path in output_paths}, expected_names)
            self.assertTrue(all(path.is_file() for path in output_paths))
            docs = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in output_paths}

            queue = docs["review-queue.json"]
            report = docs["impact-report.json"]
            self.assertTrue(queue["pending_package"])
            self.assertEqual(queue["pending_item_ids"], all_new_item_ids)
            self.assertEqual(docs["inherited-evidence.json"]["items"], [])
            self.assertFalse(report["old_evidence_verified"])
            self.assertIn("old_review_unverified", report["reason_codes"])
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)
            self.assertFalse((paths["manifest"].parent / "workflow-stages" / "impact-unverified-old-review"
                              / "submission.json").exists())

    def test_partial_identity_mapping_routes_entire_package_to_review(self) -> None:
        from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-partial-identity-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            request = write_compare_request(paths, stage_id="impact-partial-identity")
            request_doc = json.loads(request.read_text(encoding="utf-8"))
            identity_path = Path(request_doc["identity_mapping_path"])
            identity_doc = json.loads(identity_path.read_text(encoding="utf-8"))
            self.assertEqual(len(identity_doc["mappings"]), 2)
            identity_doc["mappings"].pop()
            identity_path.write_text(json.dumps(identity_doc), encoding="utf-8")

            ledger_before = paths["old_ledger"].read_bytes()
            all_new_item_ids = sorted(item["item_id"] for item in paths["new_package"]["items"])
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            output_paths = [Path(value) for value in output["output_files"]]
            expected_names = {"impact-report.json", "inherited-evidence.json", "review-queue.json",
                              "stage-manifest.json"}
            self.assertEqual({path.name for path in output_paths}, expected_names)
            self.assertTrue(all(path.is_file() for path in output_paths))
            docs = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in output_paths}

            queue = docs["review-queue.json"]
            report = docs["impact-report.json"]
            self.assertTrue(queue["pending_package"])
            self.assertEqual(queue["pending_item_ids"], all_new_item_ids)
            self.assertEqual(docs["inherited-evidence.json"]["items"], [])
            self.assertIn("item_identity_mapping_incomplete", report["reason_codes"])
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)

    def test_typed_loader_rejects_extra_output_even_when_declared_and_hashed(self) -> None:
        import hashlib

        from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-extra-output-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            request = write_compare_request(paths, stage_id="impact-extra-output")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            output_paths = [Path(value) for value in output["output_files"]]
            report_paths = {path.name: path for path in output_paths
                            if path.name in {"impact-report.json", "inherited-evidence.json", "review-queue.json"}}
            self.assertEqual(set(report_paths), {"impact-report.json", "inherited-evidence.json", "review-queue.json"})
            report_bytes_before = {name: path.read_bytes() for name, path in report_paths.items()}
            ledger_before = paths["old_ledger"].read_bytes()
            stage_path = next(path for path in output_paths if path.name == "stage-manifest.json")
            script_dir = str(ROOT / "scripts")
            sys.path.insert(0, script_dir)
            try:
                import review_impact
                from workflow_contract import workflow_stage_sha256
                from job_contract import canonical_json
            finally:
                sys.path.remove(script_dir)
            intact = review_impact.load_review_impact_stage(stage_path, allow_controlled_test=True)
            self.assertTrue(intact["current"])

            extra_bytes = b'{"unrelated": true}\n'
            extra_path = stage_path.parent / "unrelated.json"
            extra_path.write_bytes(extra_bytes)
            stage_record = json.loads(stage_path.read_text(encoding="utf-8"))
            stage_record["outputs"].append({"path": "unrelated.json",
                                            "sha256": hashlib.sha256(extra_bytes).hexdigest()})
            stage_record["manifest_sha256"] = workflow_stage_sha256(stage_record)
            stage_path.write_bytes(canonical_json(stage_record))

            with self.assertRaises(review_impact.WorkflowError) as rejected:
                review_impact.load_review_impact_stage(stage_path, allow_controlled_test=True)
            self.assertEqual(rejected.exception.code, "review_impact_outputs_invalid")
            self.assertEqual({name: path.read_bytes() for name, path in report_paths.items()}, report_bytes_before)
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)

    def test_ambiguous_identity_mapping_routes_entire_package_to_review(self) -> None:
        from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-ambiguous-identity-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            request = write_compare_request(paths, stage_id="impact-ambiguous-identity")
            request_doc = json.loads(request.read_text(encoding="utf-8"))
            identity_path = Path(request_doc["identity_mapping_path"])
            identity_doc = json.loads(identity_path.read_text(encoding="utf-8"))
            self.assertEqual(len(identity_doc["mappings"]), 2)
            identity_doc["mappings"].append(dict(identity_doc["mappings"][0]))
            identity_path.write_text(json.dumps(identity_doc), encoding="utf-8")

            ledger_before = paths["old_ledger"].read_bytes()
            all_new_item_ids = sorted(item["item_id"] for item in paths["new_package"]["items"])
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            output_paths = [Path(value) for value in output["output_files"]]
            expected_names = {"impact-report.json", "inherited-evidence.json", "review-queue.json",
                              "stage-manifest.json"}
            self.assertEqual({path.name for path in output_paths}, expected_names)
            self.assertTrue(all(path.is_file() for path in output_paths))
            docs = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in output_paths}
            queue = docs["review-queue.json"]
            report = docs["impact-report.json"]
            self.assertTrue(queue["pending_package"])
            self.assertEqual(queue["pending_item_ids"], all_new_item_ids)
            self.assertEqual(docs["inherited-evidence.json"]["items"], [])
            self.assertIn("item_identity_mapping_ambiguous", report["reason_codes"])
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)

    def test_unverifiable_old_bundle_blocks_without_stage_and_new_gate_runs_first(self) -> None:
        from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-unverified-old-bundle-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            old_package = paths["old_package"]
            new_package = paths["new_package"]
            old_note = (paths["old_bundle"].parent / "staging" / "packages" / old_package["stable_id"]
                        / f"{old_package['package_version']}.md")
            new_note = (paths["new_bundle"].parent / "staging" / "packages" / new_package["stable_id"]
                        / f"{new_package['package_version']}.md")
            self.assertTrue(old_note.is_file())
            self.assertTrue(new_note.is_file())
            ledger_before = paths["old_ledger"].read_bytes()

            old_request = write_compare_request(paths, stage_id="impact-old-bundle-unverified-old")
            old_note.write_bytes(old_note.read_bytes() + b"\nsynthetic old bundle evidence changed\n")
            old_result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request",
                                         str(old_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(old_result.returncode, 2, old_result.stdout + old_result.stderr)
            old_response = json.loads(old_result.stdout)
            self.assertEqual(old_response["code"], "old_bundle_unverified")
            self.assertEqual(old_response["output_files"], [])
            self.assertIn("entire new package remains pending review", " ".join(old_response["next_steps"]).lower())
            old_stage_dir = paths["manifest"].parent / "workflow-stages" / "impact-old-bundle-unverified-old"
            self.assertFalse(old_stage_dir.exists())
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)

            new_request = write_compare_request(paths, stage_id="impact-old-bundle-unverified-new")
            new_note.write_bytes(new_note.read_bytes() + b"\nsynthetic new bundle evidence changed\n")
            new_result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request",
                                         str(new_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(new_result.returncode, 4, new_result.stdout + new_result.stderr)
            new_response = json.loads(new_result.stdout)
            self.assertEqual(new_response["code"], "stage_conflict")
            self.assertEqual(new_response["output_files"], [])
            new_stage_dir = paths["manifest"].parent / "workflow-stages" / "impact-old-bundle-unverified-new"
            self.assertFalse(new_stage_dir.exists())
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)

    def test_repeat_and_typed_consumer_preserve_verified_provenance(self) -> None:
        import hashlib

        from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-repeat-provenance-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            request = write_compare_request(paths, stage_id="impact-repeat-provenance")
            first = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                   cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            first_response = json.loads(first.stdout)
            first_paths = [Path(value) for value in first_response["output_files"]]
            self.assertEqual({path.name for path in first_paths},
                             {"impact-report.json", "inherited-evidence.json", "review-queue.json",
                              "stage-manifest.json"})
            first_bytes = {path: path.read_bytes() for path in first_paths}
            ledger_before = paths["old_ledger"].read_bytes()

            second = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            second_response = json.loads(second.stdout)
            self.assertEqual(second_response["code"], "idempotent")
            second_paths = [Path(value) for value in second_response["output_files"]]
            self.assertEqual(set(second_paths), set(first_paths))
            self.assertEqual({path: path.read_bytes() for path in second_paths}, first_bytes)
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)

            stage_path = next(path for path in first_paths if path.name == "stage-manifest.json")
            script_dir = str(ROOT / "scripts")
            sys.path.insert(0, script_dir)
            try:
                import review_impact
                from workflow_contract import workflow_stage_sha256
                from job_contract import canonical_json
            finally:
                sys.path.remove(script_dir)
            with self.assertRaises(review_impact.WorkflowError) as forbidden:
                review_impact.load_review_impact_stage(stage_path, allow_controlled_test=False)
            self.assertEqual(forbidden.exception.code, "controlled_test_forbidden")
            current = review_impact.load_review_impact_stage(stage_path, allow_controlled_test=True)
            self.assertTrue(current["current"])

            inherited_path = stage_path.parent / "inherited-evidence.json"
            inherited = json.loads(inherited_path.read_text(encoding="utf-8"))
            self.assertTrue(inherited["items"])
            inherited["items"][0]["original_reviewer_id"] = "forged-synthetic-reviewer"
            inherited_path.write_bytes(canonical_json(inherited))
            stage_record = json.loads(stage_path.read_text(encoding="utf-8"))
            output_entry = next(item for item in stage_record["outputs"]
                                if item["path"] == "inherited-evidence.json")
            output_entry["sha256"] = hashlib.sha256(inherited_path.read_bytes()).hexdigest()
            stage_record["manifest_sha256"] = workflow_stage_sha256(stage_record)
            stage_path.write_bytes(canonical_json(stage_record))

            with self.assertRaises(review_impact.WorkflowError) as stale:
                review_impact.load_review_impact_stage(stage_path, allow_controlled_test=True)
            self.assertEqual(stale.exception.code, "review_impact_stage_stale")
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)

    def test_typed_consumer_rejects_non_boolean_test_only_in_each_report(self) -> None:
        import hashlib

        from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

        with tempfile.TemporaryDirectory(prefix="esa-review-impact-strict-test-only-") as temporary:
            paths = create_accepted_two_item_comparison(Path(temporary))
            request = write_compare_request(paths, stage_id="impact-strict-test-only")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "compare", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output_paths = [Path(value) for value in json.loads(result.stdout)["output_files"]]
            stage_path = next(path for path in output_paths if path.name == "stage-manifest.json")
            report_paths = [path for path in output_paths if path != stage_path]
            self.assertEqual({path.name for path in report_paths},
                             {"impact-report.json", "inherited-evidence.json", "review-queue.json"})
            original_reports = {path: path.read_bytes() for path in report_paths}
            original_manifest = stage_path.read_bytes()
            ledger_before = paths["old_ledger"].read_bytes()

            script_dir = str(ROOT / "scripts")
            sys.path.insert(0, script_dir)
            try:
                import review_impact
                from workflow_contract import workflow_stage_sha256
                from job_contract import canonical_json
            finally:
                sys.path.remove(script_dir)

            valid = review_impact.load_review_impact_stage(stage_path, allow_controlled_test=True)
            self.assertTrue(valid["current"])
            for report_path in report_paths:
                with self.subTest(report=report_path.name):
                    try:
                        report = json.loads(original_reports[report_path])
                        self.assertIs(report["test_only"], True)
                        report["test_only"] = 1
                        report_bytes = canonical_json(report)
                        report_path.write_bytes(report_bytes)

                        stage_record = json.loads(original_manifest)
                        output_entry = next(item for item in stage_record["outputs"]
                                            if item["path"] == report_path.name)
                        output_entry["sha256"] = hashlib.sha256(report_bytes).hexdigest()
                        stage_record["manifest_sha256"] = workflow_stage_sha256(stage_record)
                        stage_path.write_bytes(canonical_json(stage_record))

                        with self.assertRaises(review_impact.WorkflowError) as invalid_schema:
                            review_impact.load_review_impact_stage(stage_path, allow_controlled_test=True)
                        self.assertEqual(invalid_schema.exception.code, "invalid_document_schema")
                        self.assertEqual(paths["old_ledger"].read_bytes(), ledger_before)
                    finally:
                        report_path.write_bytes(original_reports[report_path])
                        stage_path.write_bytes(original_manifest)

if __name__ == "__main__":
    unittest.main(verbosity=2)
