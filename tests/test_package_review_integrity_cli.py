"""Public package-review CLI history-integrity behavior."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "package_review.py"


def canonical_json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


class PackageReviewHistoryIntegrityCliTests(unittest.TestCase):
    def test_forged_reviewer_in_resigned_history_cannot_seed_new_hold(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-pr-hist-") as temporary:
            root = Path(temporary).resolve()
            from tests import test_review_vault_cli as review_vault_tests

            rv = review_vault_tests.ReviewVaultCliTests()
            manifest, bundle_stage, policy_path, review_root = rv.prepare_bundle(root)
            apply_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="history-apply", allow_write=True)
            code, output = rv.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, output["status"]), (0, "complete"), output)

            bundle = json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
            package = bundle["packages"][0]
            scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                           for item in package["items"]]
            scope_payload = {"package_id": package["stable_id"], "package_version": package["package_version"],
                             "items": scope_items}
            scope_sha = hashlib.sha256(canonical_json(scope_payload)).hexdigest()

            def materials(directory_name: str, submission_id: str, reviewer_id: str):
                directory = review_root / "audit-packages" / directory_name
                directory.mkdir(parents=True)
                evidence = directory / "review-note.txt"
                evidence.write_text("Synthetic hold rationale for controlled testing.\n", encoding="utf-8")
                decision = {
                    "schema_version": "1.0", "submission_id": submission_id, "reviewer_id": reviewer_id,
                    "submitted_at": datetime.now(timezone.utc).isoformat(), "job_id": bundle["job_id"],
                    "input_identity": bundle["input_identity"], "standard_id": bundle["standard_id"],
                    "edition": bundle["edition"], "source_sha256": bundle["source_sha256"],
                    "package_id": package["stable_id"], "package_version": package["package_version"],
                    "topic": package["topic"], "scope_items": scope_items, "scope_sha256": scope_sha,
                    "quality_epoch": bundle["quality_epoch"],
                    "exception_dispositions": [{"exception_id": item["exception_id"],
                        "content_sha256": item["content_sha256"], "disposition": "hold"}
                        for item in package["exceptions"]],
                    "decision": "hold", "reviewer_roles": ["package_review"],
                    "approval_evidence": [{"path": f"audit-packages/{directory_name}/review-note.txt",
                        "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}],
                    "evidence_kind": "test_only",
                }
                config = {
                    "schema_version": "1.0", "reviewer_id": reviewer_id,
                    "display_name": "Synthetic reviewer", "evidence_kind": "test_only",
                    "authorized_roles": ["package_review"],
                    "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
                        "topic": package["topic"], "package_id": package["stable_id"]},
                    "required_extra_roles": [], "config_evidence": [],
                }
                decision_path, config_path = directory / "decision.json", directory / "reviewer-config.json"
                decision_path.write_text(json.dumps(decision, ensure_ascii=False), encoding="utf-8")
                config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
                return directory, decision_path, config_path

            first_dir, first_decision, first_config = materials("history-first", "history-submission-001", "synthetic-reviewer")
            verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="history-verify-first")
            verify_data = json.loads(verify_request.read_text(encoding="utf-8"))
            verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "history-apply" / "stage-manifest.json")
            verify_data["decision_relative_paths"] = ["history-first/decision.json",
                "history-first/reviewer-config.json", "history-first/review-note.txt"]
            verify_request.write_text(json.dumps(verify_data), encoding="utf-8")
            code, output = rv.controlled_invoke("verify", verify_request, review_root)
            self.assertEqual((code, output["status"]), (0, "complete"), output)

            first_submit_request = root / "history-submit-first.json"
            first_submit_request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "history-submit-first",
                "bundle_stage_manifest_path": str(bundle_stage),
                "review_vault_verify_stage_manifest_path": str(
                    manifest.parent / "workflow-stages" / "history-verify-first" / "stage-manifest.json"),
                "decision_path": str(first_decision), "reviewer_config_path": str(first_config),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request",
                                     str(first_submit_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual((result.returncode, json.loads(result.stdout)["code"]), (0, "held"),
                             result.stdout + result.stderr)
            old_stage = manifest.parent / "workflow-stages" / "history-submit-first"
            old_stage_manifest = old_stage / "stage-manifest.json"
            decision_before = first_decision.read_bytes()
            config_before = first_config.read_bytes()
            evidence_before = (first_dir / "review-note.txt").read_bytes()

            # Simulate a self-consistent re-sign of the prior snapshot after changing its actor.
            submission_path, ledger_path = old_stage / "submission.json", old_stage / "ledger.json"
            submission_before = submission_path.read_bytes()
            submission = json.loads(submission_path.read_text(encoding="utf-8"))
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            submission["reviewer_id"] = "forged-reviewer"
            ledger["events"][-1] = submission
            submission_path.write_bytes(canonical_json(submission))
            ledger_path.write_bytes(canonical_json(ledger))
            stage_record = json.loads(old_stage_manifest.read_text(encoding="utf-8"))
            output_hashes = {"submission.json": hashlib.sha256(submission_path.read_bytes()).hexdigest(),
                             "ledger.json": hashlib.sha256(ledger_path.read_bytes()).hexdigest()}
            for item in stage_record["outputs"]:
                item["sha256"] = output_hashes[item["path"]]
            stage_record.pop("manifest_sha256", None)
            stage_record["manifest_sha256"] = hashlib.sha256(canonical_json(stage_record)).hexdigest()
            old_stage_manifest.write_bytes(canonical_json(stage_record))

            second_dir, second_decision, second_config = materials(
                "history-second", "history-submission-002", "synthetic-reviewer")
            second_verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                     stage_id="history-verify-second")
            second_data = json.loads(second_verify_request.read_text(encoding="utf-8"))
            second_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "history-apply" / "stage-manifest.json")
            second_data["decision_relative_paths"] = ["history-first/decision.json",
                "history-first/reviewer-config.json", "history-first/review-note.txt",
                "history-second/decision.json", "history-second/reviewer-config.json", "history-second/review-note.txt"]
            second_verify_request.write_text(json.dumps(second_data), encoding="utf-8")
            code, output = rv.controlled_invoke("verify", second_verify_request, review_root)
            self.assertEqual((code, output["status"]), (0, "complete"), output)

            second_request_data = json.loads(first_submit_request.read_text(encoding="utf-8"))
            second_request_data.update({"stage_id": "history-submit-second",
                "review_vault_verify_stage_manifest_path": str(
                    manifest.parent / "workflow-stages" / "history-verify-second" / "stage-manifest.json"),
                "decision_path": str(second_decision), "reviewer_config_path": str(second_config)})
            second_request = root / "history-submit-second.json"
            second_request.write_text(json.dumps(second_request_data), encoding="utf-8")
            rejected = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request",
                                       str(second_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(rejected.returncode, 4, rejected.stdout + rejected.stderr)
            self.assertEqual(json.loads(rejected.stdout)["status"], "conflict")
            self.assertFalse((manifest.parent / "workflow-stages" / "history-submit-second").exists())
            self.assertEqual(first_decision.read_bytes(), decision_before)
            self.assertEqual(first_config.read_bytes(), config_before)
            self.assertEqual((first_dir / "review-note.txt").read_bytes(), evidence_before)

            self.assertTrue(second_dir.is_dir())

            # Restore the genuine first event, then add an invented predecessor with no origin stage.
            real_submission = json.loads(submission_before.decode("utf-8"))
            phantom_submission = json.loads(canonical_json(real_submission).decode("utf-8"))
            phantom_submission["submission_id"] = "never-submitted-phantom"
            phantom_submission["reviewer_id"] = "phantom-reviewer"
            submission_path.write_bytes(canonical_json(real_submission))
            ledger["events"] = [phantom_submission, real_submission]
            ledger_path.write_bytes(canonical_json(ledger))
            stage_record = json.loads(old_stage_manifest.read_text(encoding="utf-8"))
            output_hashes = {"submission.json": hashlib.sha256(submission_path.read_bytes()).hexdigest(),
                             "ledger.json": hashlib.sha256(ledger_path.read_bytes()).hexdigest()}
            for item in stage_record["outputs"]:
                item["sha256"] = output_hashes[item["path"]]
            stage_record.pop("manifest_sha256", None)
            stage_record["manifest_sha256"] = hashlib.sha256(canonical_json(stage_record)).hexdigest()
            old_stage_manifest.write_bytes(canonical_json(stage_record))

            phantom_rejected = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request",
                                               str(second_request)], cwd=ROOT, capture_output=True,
                                              text=True, encoding="utf-8")
            self.assertEqual(phantom_rejected.returncode, 4, phantom_rejected.stdout + phantom_rejected.stderr)
            self.assertEqual(json.loads(phantom_rejected.stdout)["status"], "conflict")
            self.assertFalse((manifest.parent / "workflow-stages" / "history-submit-second").exists())
            self.assertEqual(first_decision.read_bytes(), decision_before)
            self.assertEqual(first_config.read_bytes(), config_before)
            self.assertEqual((first_dir / "review-note.txt").read_bytes(), evidence_before)

            ledger_before_status = ledger_path.read_bytes()
            status = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "status", "--request",
                                     str(first_submit_request)], cwd=ROOT, capture_output=True,
                                    text=True, encoding="utf-8")
            self.assertEqual(status.returncode, 4, status.stdout + status.stderr)
            self.assertEqual(json.loads(status.stdout)["status"], "conflict")
            self.assertEqual(ledger_path.read_bytes(), ledger_before_status)
