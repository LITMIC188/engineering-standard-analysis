"""Public package-review CLI behavior over a synthetic verified review Vault."""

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


class PackageReviewCliTests(unittest.TestCase):
    def test_source_pending_package_accept_requires_exact_source_review_evidence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-pr-source-close-") as temporary:
            root = Path(temporary).resolve()
            from tests.package_review_fixtures import build_package_review_bundle
            from tests import test_review_vault_cli as review_vault_tests

            paths = build_package_review_bundle(root, suffix="source-close", source_mode="pending_review")
            manifest, bundle_stage = paths["manifest"], paths["bundle_stage"]
            policy_path, review_root = paths["policy"], paths["review_root"]
            rv = review_vault_tests.ReviewVaultCliTests()
            apply_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="source-close-apply", allow_write=True)
            code, applied = rv.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, applied["status"]), (0, "complete"), applied)
            bundle = json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(bundle["packages"]), 1)
            package = bundle["packages"][0]
            source_exceptions = [item for item in package["exceptions"] if item["type"] == "source_pending_review"]
            self.assertTrue(source_exceptions)
            self.assertTrue(package["unresolved_requirements"])
            source_scope = [{
                "exception_id": item["exception_id"], "exception_sha256": item["content_sha256"],
                "affected_item_ids": item["affected_item_ids"],
                "affected_requirement_ids": item["affected_requirement_ids"],
                "source_locators": item["details"]["source_locators"],
            } for item in source_exceptions]
            scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                           for item in package["items"]]
            scope_payload = {"package_id": package["stable_id"], "package_version": package["package_version"],
                             "items": scope_items}
            material_dir = review_root / "audit-packages" / "source-close"
            material_dir.mkdir(parents=True)
            authority_path = material_dir / "authority.txt"
            approval_path = material_dir / "approval-note.txt"
            source_review_path = material_dir / "source-review.json"
            authority_path.write_text("Synthetic source-review authorization for controlled testing.\n", encoding="utf-8")
            approval_path.write_text("Synthetic package approval for controlled testing.\n", encoding="utf-8")
            reviewer_id = "synthetic-source-reviewer"
            source_review = {
                "schema_version": "1.0", "review_category": "source_review", "reviewer_id": reviewer_id,
                "job_id": bundle["job_id"], "source_sha256": bundle["source_sha256"],
                "package_id": package["stable_id"], "package_version": package["package_version"],
                "quality_epoch": package["quality_epoch"], "evidence_kind": "test_only",
                "conclusion": "accepted", "reviewed_at": datetime.now(timezone.utc).isoformat(),
                "source_scope": source_scope,
            }
            source_review_path.write_text(json.dumps(source_review, ensure_ascii=False), encoding="utf-8")
            required_roles = ["package_review", "engineering_review", "safety_review", "source_review"]
            decision = {
                "schema_version": "1.0", "submission_id": "source-close-001",
                "reviewer_id": reviewer_id, "submitted_at": datetime.now(timezone.utc).isoformat(),
                "job_id": bundle["job_id"], "input_identity": bundle["input_identity"],
                "standard_id": bundle["standard_id"], "edition": bundle["edition"],
                "source_sha256": bundle["source_sha256"], "package_id": package["stable_id"],
                "package_version": package["package_version"], "topic": package["topic"],
                "scope_items": scope_items,
                "scope_sha256": hashlib.sha256((json.dumps(scope_payload, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":")) + "\n").encode("utf-8")).hexdigest(),
                "quality_epoch": bundle["quality_epoch"],
                "exception_dispositions": [
                    {"exception_id": item["exception_id"], "content_sha256": item["content_sha256"],
                     "disposition": "accept"} for item in package["exceptions"]],
                "decision": "accept", "reviewer_roles": required_roles,
                "approval_evidence": [
                    {"path": "audit-packages/source-close/approval-note.txt",
                     "sha256": hashlib.sha256(approval_path.read_bytes()).hexdigest()},
                    {"path": "audit-packages/source-close/source-review.json",
                     "sha256": hashlib.sha256(source_review_path.read_bytes()).hexdigest()},
                ], "evidence_kind": "test_only",
            }
            config = {
                "schema_version": "1.0", "reviewer_id": reviewer_id,
                "display_name": "Synthetic source reviewer", "evidence_kind": "test_only",
                "authorized_roles": required_roles,
                "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
                    "topic": package["topic"], "package_id": package["stable_id"]},
                "required_extra_roles": required_roles[1:],
                "config_evidence": [{"path": "audit-packages/source-close/authority.txt",
                    "sha256": hashlib.sha256(authority_path.read_bytes()).hexdigest()}],
            }
            decision_path, config_path = material_dir / "decision.json", material_dir / "reviewer-config.json"
            decision_path.write_text(json.dumps(decision), encoding="utf-8")
            config_path.write_text(json.dumps(config), encoding="utf-8")
            verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="source-close-verify")
            verify_data = json.loads(verify_request.read_text(encoding="utf-8"))
            verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "source-close-apply" / "stage-manifest.json")
            verify_data["decision_relative_paths"] = [
                "source-close/decision.json", "source-close/reviewer-config.json", "source-close/authority.txt",
                "source-close/approval-note.txt", "source-close/source-review.json"]
            verify_request.write_text(json.dumps(verify_data), encoding="utf-8")
            verify_code, verified = rv.controlled_invoke("verify", verify_request, review_root)
            self.assertEqual((verify_code, verified["status"]), (0, "complete"), verified)
            request = root / "source-close-submit-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "source-close-submit",
                "bundle_stage_manifest_path": str(bundle_stage),
                "review_vault_verify_stage_manifest_path": str(
                    manifest.parent / "workflow-stages" / "source-close-verify" / "stage-manifest.json"),
                "decision_path": str(decision_path), "reviewer_config_path": str(config_path),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual((output["status"], output["code"]), ("complete", "accepted"))
            stage_dir = manifest.parent / "workflow-stages" / "source-close-submit"
            submission = json.loads((stage_dir / "submission.json").read_text(encoding="utf-8"))
            self.assertTrue(submission["test_only"])
            self.assertEqual(submission["decision"], "accept")
            self.assertIn("source_pending_review", [item["type"] for item in package["exceptions"]])
            self.assertTrue(package["unresolved_requirements"])
            self.assertEqual(json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))["professional_approval"], False)

            # A separately verified source-review note with the wrong scope
            # must not close the pending exception or alter the accepted note.
            bad_dir = review_root / "audit-packages" / "source-close-bad-scope"
            bad_dir.mkdir()
            bad_authority = bad_dir / "authority.txt"
            bad_approval = bad_dir / "approval-note.txt"
            bad_source = bad_dir / "source-review.json"
            bad_authority.write_bytes(authority_path.read_bytes())
            bad_approval.write_bytes(approval_path.read_bytes())
            bad_source_doc = json.loads(source_review_path.read_text(encoding="utf-8"))
            bad_source_doc["source_scope"][0]["exception_sha256"] = "0" * 64
            bad_source.write_text(json.dumps(bad_source_doc, ensure_ascii=False), encoding="utf-8")
            bad_decision = {**decision, "submission_id": "source-close-bad-scope-001", "approval_evidence": [
                {"path": "audit-packages/source-close-bad-scope/approval-note.txt",
                 "sha256": hashlib.sha256(bad_approval.read_bytes()).hexdigest()},
                {"path": "audit-packages/source-close-bad-scope/source-review.json",
                 "sha256": hashlib.sha256(bad_source.read_bytes()).hexdigest()}]}
            bad_config = {**config, "config_evidence": [{"path": "audit-packages/source-close-bad-scope/authority.txt",
                "sha256": hashlib.sha256(bad_authority.read_bytes()).hexdigest()}]}
            bad_decision_path, bad_config_path = bad_dir / "decision.json", bad_dir / "reviewer-config.json"
            bad_decision_path.write_text(json.dumps(bad_decision), encoding="utf-8")
            bad_config_path.write_text(json.dumps(bad_config), encoding="utf-8")
            bad_verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                stage_id="source-close-bad-scope-verify")
            bad_verify_data = json.loads(bad_verify_request.read_text(encoding="utf-8"))
            bad_verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "source-close-apply" / "stage-manifest.json")
            bad_verify_data["decision_relative_paths"] = ["source-close-bad-scope/decision.json",
                "source-close-bad-scope/reviewer-config.json", "source-close-bad-scope/authority.txt",
                "source-close-bad-scope/approval-note.txt", "source-close-bad-scope/source-review.json"]
            bad_verify_request.write_text(json.dumps(bad_verify_data), encoding="utf-8")
            bad_verify_code, bad_verified = rv.controlled_invoke("verify", bad_verify_request, review_root)
            self.assertEqual((bad_verify_code, bad_verified["status"]), (0, "complete"), bad_verified)
            bad_submit_request = root / "source-close-bad-scope-submit.json"
            bad_submit_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "source-close-bad-scope-submit", "bundle_stage_manifest_path": str(bundle_stage),
                "review_vault_verify_stage_manifest_path": str(manifest.parent / "workflow-stages" /
                    "source-close-bad-scope-verify" / "stage-manifest.json"), "decision_path": str(bad_decision_path),
                "reviewer_config_path": str(bad_config_path), "allow_controlled_test": True}), encoding="utf-8")
            bad_submit = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(bad_submit_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(bad_submit.returncode, 2, bad_submit.stdout + bad_submit.stderr)
            self.assertEqual(json.loads(bad_submit.stdout)["code"], "acceptance_pending")
            self.assertFalse((manifest.parent / "workflow-stages" / "source-close-bad-scope-submit").exists())

    def test_source_safety_risk_cannot_be_removed_from_acceptance_roles(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-pr-source-risk-") as temporary:
            root = Path(temporary).resolve()
            from tests.package_review_fixtures import build_package_review_bundle
            from tests import test_review_vault_cli as review_vault_tests

            paths = build_package_review_bundle(root, suffix="source-risk", source_mode="pending_review")
            manifest, bundle_stage = paths["manifest"], paths["bundle_stage"]
            policy_path, review_root = paths["policy"], paths["review_root"]
            rv = review_vault_tests.ReviewVaultCliTests()
            apply_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                stage_id="source-risk-apply", allow_write=True)
            code, applied = rv.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, applied["status"]), (0, "complete"), applied)
            bundle = json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
            package = bundle["packages"][0]
            exceptions = [item for item in package["exceptions"] if item["type"] == "source_pending_review"]
            scope = [{"exception_id": item["exception_id"], "exception_sha256": item["content_sha256"],
                "affected_item_ids": item["affected_item_ids"], "affected_requirement_ids": item["affected_requirement_ids"],
                "source_locators": item["details"]["source_locators"]} for item in exceptions]
            items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]} for item in package["items"]]
            payload = {"package_id": package["stable_id"], "package_version": package["package_version"], "items": items}
            material = review_root / "audit-packages" / "source-risk"
            material.mkdir(parents=True)
            authority, approval, source = material / "authority.txt", material / "approval.txt", material / "source-review.json"
            authority.write_text("Synthetic source reviewer authority.\n", encoding="utf-8")
            approval.write_text("Synthetic package approval.\n", encoding="utf-8")
            reviewer = "synthetic-source-risk-reviewer"
            source.write_text(json.dumps({"schema_version": "1.0", "review_category": "source_review",
                "reviewer_id": reviewer, "job_id": bundle["job_id"], "source_sha256": bundle["source_sha256"],
                "package_id": package["stable_id"], "package_version": package["package_version"],
                "quality_epoch": package["quality_epoch"], "evidence_kind": "test_only", "conclusion": "accepted",
                "reviewed_at": datetime.now(timezone.utc).isoformat(), "source_scope": scope}), encoding="utf-8")
            roles = ["package_review", "engineering_review", "source_review"]
            decision = {"schema_version": "1.0", "submission_id": "source-risk-001", "reviewer_id": reviewer,
                "submitted_at": datetime.now(timezone.utc).isoformat(), "job_id": bundle["job_id"],
                "input_identity": bundle["input_identity"], "standard_id": bundle["standard_id"], "edition": bundle["edition"],
                "source_sha256": bundle["source_sha256"], "package_id": package["stable_id"],
                "package_version": package["package_version"], "topic": package["topic"], "scope_items": items,
                "scope_sha256": hashlib.sha256((json.dumps(payload, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":")) + "\n").encode()).hexdigest(), "quality_epoch": bundle["quality_epoch"],
                "exception_dispositions": [{"exception_id": item["exception_id"], "content_sha256": item["content_sha256"],
                    "disposition": "accept"} for item in package["exceptions"]], "decision": "accept",
                "reviewer_roles": roles, "approval_evidence": [
                    {"path": "audit-packages/source-risk/approval.txt", "sha256": hashlib.sha256(approval.read_bytes()).hexdigest()},
                    {"path": "audit-packages/source-risk/source-review.json", "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}],
                "evidence_kind": "test_only"}
            config = {"schema_version": "1.0", "reviewer_id": reviewer, "display_name": "Synthetic source reviewer",
                "evidence_kind": "test_only", "authorized_roles": roles,
                "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
                    "topic": package["topic"], "package_id": package["stable_id"]}, "required_extra_roles": roles[1:],
                "config_evidence": [{"path": "audit-packages/source-risk/authority.txt",
                    "sha256": hashlib.sha256(authority.read_bytes()).hexdigest()}]}
            decision_path, config_path = material / "decision.json", material / "reviewer-config.json"
            decision_path.write_text(json.dumps(decision), encoding="utf-8")
            config_path.write_text(json.dumps(config), encoding="utf-8")
            verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root, stage_id="source-risk-verify")
            verify_data = json.loads(verify_request.read_text(encoding="utf-8"))
            verify_data["transaction_stage_manifest_path"] = str(manifest.parent / "workflow-stages" / "source-risk-apply" / "stage-manifest.json")
            verify_data["decision_relative_paths"] = ["source-risk/decision.json", "source-risk/reviewer-config.json",
                "source-risk/authority.txt", "source-risk/approval.txt", "source-risk/source-review.json"]
            verify_request.write_text(json.dumps(verify_data), encoding="utf-8")
            code, verified = rv.controlled_invoke("verify", verify_request, review_root)
            self.assertEqual((code, verified["status"]), (0, "complete"), verified)
            request = root / "source-risk-submit.json"
            request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "source-risk-submit", "bundle_stage_manifest_path": str(bundle_stage),
                "review_vault_verify_stage_manifest_path": str(manifest.parent / "workflow-stages" / "source-risk-verify" / "stage-manifest.json"),
                "decision_path": str(decision_path), "reviewer_config_path": str(config_path), "allow_controlled_test": True}), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual((output["status"], output["code"]), ("blocked", "acceptance_pending"))

    def _assert_package_review_submission(
            self, *, requirement_level: str = "mandatory", risk_tier: str = "engineering",
            case_name: str = "package-review", extra_decision_role: str | None = None,
            decision_package_version: str | None = None,
            expected_status: str = "blocked", expected_code: str = "acceptance_pending") -> None:
        with tempfile.TemporaryDirectory(prefix="esa-pr-unknown-requirement-risk-") as temporary:
            root = Path(temporary).resolve()
            from tests.package_review_fixtures import build_package_review_bundle
            from tests import test_review_vault_cli as review_vault_tests

            paths = build_package_review_bundle(root, suffix=case_name,
                requirement_level=requirement_level, risk_tier=risk_tier)
            manifest, bundle_stage = paths["manifest"], paths["bundle_stage"]
            policy_path, review_root = paths["policy"], paths["review_root"]
            rv = review_vault_tests.ReviewVaultCliTests()
            apply_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                stage_id="unknown-risk-apply", allow_write=True)
            code, applied = rv.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, applied["status"]), (0, "complete"), applied)

            bundle = json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
            package = bundle["packages"][0]
            scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                           for item in package["items"]]
            scope_payload = {"package_id": package["stable_id"], "package_version": package["package_version"],
                             "items": scope_items}
            material = review_root / "audit-packages" / "unknown-requirement-risk"
            material.mkdir(parents=True)
            authority = material / "authority.txt"
            approval = material / "approval.txt"
            authority.write_text("Synthetic professional authorization for controlled testing.\n", encoding="utf-8")
            approval.write_text("Synthetic package approval for controlled testing.\n", encoding="utf-8")
            reviewer = "synthetic-unknown-risk-reviewer"
            roles = ["package_review", "engineering_review", "safety_review"]
            submitted_roles = roles + ([extra_decision_role] if extra_decision_role is not None else [])
            decision = {
                "schema_version": "1.0", "submission_id": "unknown-risk-001", "reviewer_id": reviewer,
                "submitted_at": datetime.now(timezone.utc).isoformat(), "job_id": bundle["job_id"],
                "input_identity": bundle["input_identity"], "standard_id": bundle["standard_id"],
                "edition": bundle["edition"], "source_sha256": bundle["source_sha256"],
                "package_id": package["stable_id"],
                "package_version": decision_package_version or package["package_version"],
                "topic": package["topic"], "scope_items": scope_items,
                "scope_sha256": hashlib.sha256((json.dumps(scope_payload, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":")) + "\n").encode("utf-8")).hexdigest(),
                "quality_epoch": bundle["quality_epoch"],
                "exception_dispositions": [{"exception_id": item["exception_id"],
                    "content_sha256": item["content_sha256"], "disposition": "accept"}
                    for item in package["exceptions"]],
                "decision": "accept", "reviewer_roles": submitted_roles,
                "approval_evidence": [{"path": "audit-packages/unknown-requirement-risk/approval.txt",
                    "sha256": hashlib.sha256(approval.read_bytes()).hexdigest()}],
                "evidence_kind": "test_only",
            }
            config = {
                "schema_version": "1.0", "reviewer_id": reviewer,
                "display_name": "Synthetic professional reviewer", "evidence_kind": "test_only",
                "authorized_roles": roles,
                "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
                    "topic": package["topic"], "package_id": package["stable_id"]},
                "required_extra_roles": roles[1:],
                "config_evidence": [{"path": "audit-packages/unknown-requirement-risk/authority.txt",
                    "sha256": hashlib.sha256(authority.read_bytes()).hexdigest()}],
            }
            decision_path, config_path = material / "decision.json", material / "reviewer-config.json"
            decision_path.write_text(json.dumps(decision), encoding="utf-8")
            config_path.write_text(json.dumps(config), encoding="utf-8")
            verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="unknown-risk-verify")
            verify_data = json.loads(verify_request.read_text(encoding="utf-8"))
            verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "unknown-risk-apply" / "stage-manifest.json")
            verify_data["decision_relative_paths"] = ["unknown-requirement-risk/decision.json",
                "unknown-requirement-risk/reviewer-config.json", "unknown-requirement-risk/authority.txt",
                "unknown-requirement-risk/approval.txt"]
            verify_request.write_text(json.dumps(verify_data), encoding="utf-8")
            verify_code, verified = rv.controlled_invoke("verify", verify_request, review_root)
            self.assertEqual((verify_code, verified["status"]), (0, "complete"), verified)

            request = root / "unknown-risk-submit-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "unknown-risk-submit",
                "bundle_stage_manifest_path": str(bundle_stage),
                "review_vault_verify_stage_manifest_path": str(manifest.parent / "workflow-stages" /
                    "unknown-risk-verify" / "stage-manifest.json"),
                "decision_path": str(decision_path), "reviewer_config_path": str(config_path),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            expected_exit = {"blocked": 2, "rejected": 3, "conflict": 4}[expected_status]
            self.assertEqual(result.returncode, expected_exit, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual((output["status"], output["code"]), (expected_status, expected_code))
            self.assertFalse((manifest.parent / "workflow-stages" / "unknown-risk-submit").exists())

    def test_unknown_requirement_risk_stays_pending_with_all_roles(self) -> None:
        self._assert_package_review_submission(
            risk_tier="unknown", case_name="unknown-requirement-risk")

    def test_unknown_requirement_level_stays_pending_with_all_roles(self) -> None:
        self._assert_package_review_submission(
            requirement_level="unknown", case_name="unknown-requirement-level")

    def test_accept_with_unauthorized_extra_reviewer_role_is_rejected(self) -> None:
        self._assert_package_review_submission(
            case_name="unauthorized-extra-role", extra_decision_role="ungranted_role",
            expected_status="rejected", expected_code="reviewer_role_unauthorized")

    def test_wrong_package_version_is_rejected_before_ledger_write(self) -> None:
        self._assert_package_review_submission(
            case_name="wrong-package-version", decision_package_version="v-" + "0" * 32,
            expected_status="conflict", expected_code="package_version_mismatch")

    def test_revise_submission_records_package_level_revise_request(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-pr-revise-") as temporary:
            root = Path(temporary).resolve()
            from tests import test_review_vault_cli as review_vault_tests

            rv = review_vault_tests.ReviewVaultCliTests()
            manifest, bundle_stage, policy_path, review_root = rv.prepare_bundle(root)
            apply_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="revise-apply", allow_write=True)
            code, applied = rv.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, applied["status"]), (0, "complete"), applied)
            bundle = json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(bundle["packages"]), 1)
            package = bundle["packages"][0]
            scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                           for item in package["items"]]
            scope_payload = {"package_id": package["stable_id"], "package_version": package["package_version"],
                             "items": scope_items}
            material_dir = review_root / "audit-packages" / "revise"
            material_dir.mkdir(parents=True)
            evidence_path = material_dir / "revision-request.txt"
            evidence_path.write_text("Synthetic package-level revision request.\n", encoding="utf-8")
            reviewer_id = "synthetic-reviewer"
            decision = {
                "schema_version": "1.0", "submission_id": "revise-submission-001",
                "reviewer_id": reviewer_id, "submitted_at": datetime.now(timezone.utc).isoformat(),
                "job_id": bundle["job_id"], "input_identity": bundle["input_identity"],
                "standard_id": bundle["standard_id"], "edition": bundle["edition"],
                "source_sha256": bundle["source_sha256"], "package_id": package["stable_id"],
                "package_version": package["package_version"], "topic": package["topic"],
                "scope_items": scope_items,
                "scope_sha256": hashlib.sha256((json.dumps(scope_payload, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":")) + "\n").encode("utf-8")).hexdigest(),
                "quality_epoch": bundle["quality_epoch"],
                "exception_dispositions": [
                    {"exception_id": item["exception_id"], "content_sha256": item["content_sha256"],
                     "disposition": "revise"} for item in package["exceptions"]],
                "decision": "revise", "reviewer_roles": ["package_review"],
                "approval_evidence": [{"path": "audit-packages/revise/revision-request.txt",
                    "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest()}],
                "evidence_kind": "test_only",
            }
            config = {
                "schema_version": "1.0", "reviewer_id": reviewer_id, "display_name": "Synthetic reviewer",
                "evidence_kind": "test_only", "authorized_roles": ["package_review"],
                "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
                    "topic": package["topic"], "package_id": package["stable_id"]},
                "required_extra_roles": [], "config_evidence": [],
            }
            decision_path, config_path = material_dir / "decision.json", material_dir / "reviewer-config.json"
            decision_path.write_text(json.dumps(decision), encoding="utf-8")
            config_path.write_text(json.dumps(config), encoding="utf-8")
            verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="revise-verify")
            verify_data = json.loads(verify_request.read_text(encoding="utf-8"))
            verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "revise-apply" / "stage-manifest.json")
            verify_data["decision_relative_paths"] = [
                "revise/decision.json", "revise/reviewer-config.json", "revise/revision-request.txt"]
            verify_request.write_text(json.dumps(verify_data), encoding="utf-8")
            verify_code, verified = rv.controlled_invoke("verify", verify_request, review_root)
            self.assertEqual((verify_code, verified["status"]), (0, "complete"), verified)
            request = root / "revise-submit-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "revise-submit",
                "bundle_stage_manifest_path": str(bundle_stage),
                "review_vault_verify_stage_manifest_path": str(
                    manifest.parent / "workflow-stages" / "revise-verify" / "stage-manifest.json"),
                "decision_path": str(decision_path), "reviewer_config_path": str(config_path),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((json.loads(result.stdout)["status"], json.loads(result.stdout)["code"]),
                             ("complete", "revise_requested"))
            stage_dir = manifest.parent / "workflow-stages" / "revise-submit"
            submission = json.loads((stage_dir / "submission.json").read_text(encoding="utf-8"))
            ledger = json.loads((stage_dir / "ledger.json").read_text(encoding="utf-8"))
            self.assertEqual((submission["decision"], submission["status"], submission["code"]),
                             ("revise", "revise_requested", "revise_requested"))
            self.assertNotEqual(submission["status"], "accepted")
            self.assertEqual([event["submission_id"] for event in ledger["events"]], ["revise-submission-001"])

    def test_controlled_complete_accept_records_one_accepted_package_event(self) -> None:
        self._assert_complete_acceptance(source_lang="en", suffix="accept-complete")

    def test_chinese_source_only_complete_acceptance_records_current_event(self) -> None:
        self._assert_complete_acceptance(source_lang="zh", suffix="accept-chinese-source-only")

    def _assert_complete_acceptance(self, *, source_lang: str, suffix: str) -> None:
        with tempfile.TemporaryDirectory(prefix=f"esa-pr-{suffix}-") as temporary:
            root = Path(temporary).resolve()
            from tests.package_review_fixtures import build_package_review_bundle
            from tests import test_review_vault_cli as review_vault_tests

            paths = build_package_review_bundle(root, suffix=suffix, source_lang=source_lang)
            manifest, bundle_stage = paths["manifest"], paths["bundle_stage"]
            policy_path, review_root = paths["policy"], paths["review_root"]
            rv = review_vault_tests.ReviewVaultCliTests()
            apply_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="accept-complete-apply", allow_write=True)
            code, applied = rv.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, applied["status"]), (0, "complete"), applied)

            bundle = json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(bundle["packages"]), 1)
            package = bundle["packages"][0]
            self.assertFalse(bundle["professional_approval"])
            if source_lang == "zh":
                self.assertIsNone(paths["semantic_stage"])
                self.assertEqual(bundle["optional_checks"]["semantic"], "not_applicable_source_only")
                self.assertEqual(package["semantic_status"], "not_applicable_source_only")
                self.assertFalse(any(item["type"] == "source_pending_review" for item in package["exceptions"]))
                self.assertTrue(all(block["source_mode"] == "ready"
                                    for item in package["items"] for block in item["content"]["source_blocks"]))
                workflow_stage_names = {path.name for path in (manifest.parent / "workflow-stages").iterdir()}
                self.assertFalse(any(name.startswith((f"{suffix}-semantic-export", f"{suffix}-semantic-import",
                                                      "translation-export-", "translation-import-"))
                                     for name in workflow_stage_names))
                article_report = json.loads((Path(paths["articles_stage"]).parent / "translation-report.json").read_text(encoding="utf-8"))
                self.assertFalse(article_report["translation_required"])
                self.assertTrue(all(row["translation_status"] == "not_required" for row in article_report["blocks"]))
            scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                           for item in package["items"]]
            scope_payload = {"package_id": package["stable_id"], "package_version": package["package_version"],
                             "items": scope_items}
            material_dir = review_root / "audit-packages" / "accept-positive"
            material_dir.mkdir(parents=True)
            authority_path = material_dir / "authority.txt"
            approval_path = material_dir / "approval-note.txt"
            authority_path.write_text("Synthetic engineering authorization for controlled testing.\n", encoding="utf-8")
            approval_path.write_text("Synthetic package approval for controlled testing.\n", encoding="utf-8")
            reviewer_id = "synthetic-engineering-reviewer"
            decision = {
                "schema_version": "1.0", "submission_id": "accept-complete-001",
                "reviewer_id": reviewer_id, "submitted_at": datetime.now(timezone.utc).isoformat(),
                "job_id": bundle["job_id"], "input_identity": bundle["input_identity"],
                "standard_id": bundle["standard_id"], "edition": bundle["edition"],
                "source_sha256": bundle["source_sha256"], "package_id": package["stable_id"],
                "package_version": package["package_version"], "topic": package["topic"],
                "scope_items": scope_items,
                "scope_sha256": hashlib.sha256((json.dumps(scope_payload, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":")) + "\n").encode("utf-8")).hexdigest(),
                "quality_epoch": bundle["quality_epoch"],
                "exception_dispositions": [
                    {"exception_id": item["exception_id"], "content_sha256": item["content_sha256"],
                     "disposition": "accept"} for item in package["exceptions"]],
                "decision": "accept", "reviewer_roles": ["package_review", "engineering_review"],
                "approval_evidence": [{"path": "audit-packages/accept-positive/approval-note.txt",
                    "sha256": hashlib.sha256(approval_path.read_bytes()).hexdigest()}],
                "evidence_kind": "test_only",
            }
            config = {
                "schema_version": "1.0", "reviewer_id": reviewer_id,
                "display_name": "Synthetic engineering reviewer", "evidence_kind": "test_only",
                "authorized_roles": ["package_review", "engineering_review"],
                "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
                                     "topic": package["topic"], "package_id": package["stable_id"]},
                "required_extra_roles": ["engineering_review"],
                "config_evidence": [{"path": "audit-packages/accept-positive/authority.txt",
                                     "sha256": hashlib.sha256(authority_path.read_bytes()).hexdigest()}],
            }
            decision_path, config_path = material_dir / "decision.json", material_dir / "reviewer-config.json"
            decision_path.write_text(json.dumps(decision), encoding="utf-8")
            config_path.write_text(json.dumps(config), encoding="utf-8")
            verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="accept-complete-verify")
            verify_data = json.loads(verify_request.read_text(encoding="utf-8"))
            verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "accept-complete-apply" / "stage-manifest.json")
            verify_data["decision_relative_paths"] = [
                "accept-positive/decision.json", "accept-positive/reviewer-config.json",
                "accept-positive/authority.txt", "accept-positive/approval-note.txt"]
            verify_request.write_text(json.dumps(verify_data), encoding="utf-8")
            verify_code, verified = rv.controlled_invoke("verify", verify_request, review_root)
            self.assertEqual((verify_code, verified["status"]), (0, "complete"), verified)

            request = root / "accept-complete-submit-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "accept-complete-submit",
                "bundle_stage_manifest_path": str(bundle_stage),
                "review_vault_verify_stage_manifest_path": str(
                    manifest.parent / "workflow-stages" / "accept-complete-verify" / "stage-manifest.json"),
                "decision_path": str(decision_path), "reviewer_config_path": str(config_path),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((json.loads(result.stdout)["status"], json.loads(result.stdout)["code"]),
                             ("complete", "accepted"))
            stage_dir = manifest.parent / "workflow-stages" / "accept-complete-submit"
            submission = json.loads((stage_dir / "submission.json").read_text(encoding="utf-8"))
            ledger = json.loads((stage_dir / "ledger.json").read_text(encoding="utf-8"))
            self.assertEqual((submission["decision"], submission["status"], submission["code"]),
                             ("accept", "accepted", "accepted"))
            self.assertTrue(submission["test_only"])
            self.assertEqual([event["submission_id"] for event in ledger["events"]], ["accept-complete-001"])
            from scripts.package_review import load_package_review_stage
            typed = load_package_review_stage(stage_dir / "stage-manifest.json", allow_controlled_test=True)
            self.assertTrue(typed["current"] and typed["accepted"])
            self.assertEqual(typed["ledger"]["events"], [typed["submission"]])
            status = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "status", "--request", str(request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
            self.assertEqual((json.loads(status.stdout)["status"], json.loads(status.stdout)["code"]),
                             ("complete", "accepted"))
            with self.assertRaises(Exception) as rejected_test_only:
                load_package_review_stage(stage_dir / "stage-manifest.json", allow_controlled_test=False)
            self.assertEqual(rejected_test_only.exception.code, "controlled_test_forbidden")
            sample_stage = Path(paths["sampling_stage"])
            sample_manifest = json.loads(sample_stage.read_text(encoding="utf-8"))
            sample_inputs = {item["role"]: item["path"] for item in sample_manifest["inputs"]}
            target_path = Path(sample_inputs["candidate_stage_manifest"])
            target_manifest = json.loads(target_path.read_text(encoding="utf-8"))
            plan_path = sample_stage.parent / "sampling-plan.json"
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            defect_evidence = root / "post-acceptance-quality-evidence.txt"
            defect_evidence.write_text("Synthetic post-acceptance source defect evidence.\n", encoding="utf-8")
            control_record = root / "post-acceptance-quality-record.json"
            control_record.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "event_id": "post-acceptance-number-defect",
                "stage_kind": "source", "phase_revision": target_manifest["manifest_sha256"],
                "population_sha256": plan["population_sha256"],
                "sampling_plan_sha256": hashlib.sha256(plan_path.read_bytes()).hexdigest(),
                "sampling_stage_manifest_path": str(sample_stage), "target_stage_manifest_path": str(target_path),
                "item_id": plan["union_ids"][0], "defect_type": "number",
                "evidence": {"path": str(defect_evidence), "sha256": hashlib.sha256(defect_evidence.read_bytes()).hexdigest()},
                "actor": "synthetic-test-actor", "occurred_at": datetime.now(timezone.utc).isoformat(),
                "evidence_kind": "test_only",
            }), encoding="utf-8")
            from tests.test_quality_control_cli import QualityControlCliTests
            QualityControlCliTests().invoke(ROOT / "scripts" / "quality_control.py",
                ["record", "--request", str(control_record)], 0)
            paused_status = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "status", "--request", str(request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(paused_status.returncode, 2, paused_status.stdout + paused_status.stderr)
            self.assertEqual(json.loads(paused_status.stdout)["code"], "quality_paused")
            replay_request_data = json.loads(request.read_text(encoding="utf-8"))
            replay_request_data["stage_id"] = "accept-complete-replay-after-pause"
            replay_request = root / "accept-replay-after-pause.json"
            replay_request.write_text(json.dumps(replay_request_data), encoding="utf-8")
            replay_after_pause = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(replay_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(replay_after_pause.returncode, 2, replay_after_pause.stdout + replay_after_pause.stderr)
            self.assertEqual(json.loads(replay_after_pause.stdout)["code"], "quality_paused")
            self.assertFalse((manifest.parent / "workflow-stages" / replay_request_data["stage_id"]).exists())

    def test_accept_without_package_approval_evidence_stays_pending(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-pr-accept-") as temporary:
            root = Path(temporary).resolve()
            from tests.package_review_fixtures import build_package_review_bundle
            from tests import test_review_vault_cli as review_vault_tests

            paths = build_package_review_bundle(root, suffix="accept-missing-proof")
            manifest, bundle_stage = paths["manifest"], paths["bundle_stage"]
            policy_path, review_root = paths["policy"], paths["review_root"]
            rv = review_vault_tests.ReviewVaultCliTests()
            apply_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="accept-proof-apply", allow_write=True)
            code, applied = rv.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, applied["status"]), (0, "complete"), applied)

            bundle = json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(bundle["packages"]), 1)
            package = bundle["packages"][0]
            scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                           for item in package["items"]]
            scope_payload = {"package_id": package["stable_id"], "package_version": package["package_version"],
                             "items": scope_items}
            material_dir = review_root / "audit-packages" / "accept-pending"
            material_dir.mkdir(parents=True)
            authority_path = material_dir / "authority.txt"
            authority_path.write_text("Synthetic authorization evidence for controlled testing.\n", encoding="utf-8")
            reviewer_id = "synthetic-engineering-reviewer"
            decision = {
                "schema_version": "1.0", "submission_id": "accept-missing-proof-001",
                "reviewer_id": reviewer_id, "submitted_at": datetime.now(timezone.utc).isoformat(),
                "job_id": bundle["job_id"], "input_identity": bundle["input_identity"],
                "standard_id": bundle["standard_id"], "edition": bundle["edition"],
                "source_sha256": bundle["source_sha256"], "package_id": package["stable_id"],
                "package_version": package["package_version"], "topic": package["topic"],
                "scope_items": scope_items,
                "scope_sha256": hashlib.sha256((json.dumps(scope_payload, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":")) + "\n").encode("utf-8")).hexdigest(),
                "quality_epoch": bundle["quality_epoch"],
                "exception_dispositions": [
                    {"exception_id": item["exception_id"], "content_sha256": item["content_sha256"],
                     "disposition": "accept"} for item in package["exceptions"]],
                "decision": "accept", "reviewer_roles": ["package_review", "engineering_review"],
                "approval_evidence": [], "evidence_kind": "test_only",
            }
            config = {
                "schema_version": "1.0", "reviewer_id": reviewer_id,
                "display_name": "Synthetic engineering reviewer", "evidence_kind": "test_only",
                "authorized_roles": ["package_review", "engineering_review"],
                "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
                                     "topic": package["topic"], "package_id": package["stable_id"]},
                "required_extra_roles": ["engineering_review"],
                "config_evidence": [{"path": "audit-packages/accept-pending/authority.txt",
                                     "sha256": hashlib.sha256(authority_path.read_bytes()).hexdigest()}],
            }
            (material_dir / "decision.json").write_text(json.dumps(decision), encoding="utf-8")
            (material_dir / "reviewer-config.json").write_text(json.dumps(config), encoding="utf-8")
            verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="accept-proof-verify")
            verify_data = json.loads(verify_request.read_text(encoding="utf-8"))
            verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "accept-proof-apply" / "stage-manifest.json")
            verify_data["decision_relative_paths"] = [
                "accept-pending/decision.json", "accept-pending/reviewer-config.json", "accept-pending/authority.txt"]
            verify_request.write_text(json.dumps(verify_data), encoding="utf-8")
            verify_code, verified = rv.controlled_invoke("verify", verify_request, review_root)
            self.assertEqual((verify_code, verified["status"]), (0, "complete"), verified)

            request = root / "accept-pending-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "accept-missing-proof",
                "bundle_stage_manifest_path": str(bundle_stage),
                "review_vault_verify_stage_manifest_path": str(
                    manifest.parent / "workflow-stages" / "accept-proof-verify" / "stage-manifest.json"),
                "decision_path": str(material_dir / "decision.json"),
                "reviewer_config_path": str(material_dir / "reviewer-config.json"),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual(output["status"], "blocked")
            self.assertEqual(output["code"], "acceptance_pending")
            self.assertFalse((manifest.parent / "workflow-stages" / "accept-missing-proof").exists())

    def test_submit_records_one_verified_package_scope_hold_without_accepting(self) -> None:
        self._assert_package_hold_history(received=False)

    def test_received_bundle_hold_replays_and_appends_to_its_original_ledger(self) -> None:
        self._assert_package_hold_history(received=True)

    def _assert_package_hold_history(self, *, received: bool) -> None:
        # Keep generated job paths short and canonical on Windows.
        with tempfile.TemporaryDirectory(prefix="esa-pr-") as temporary:
            root = Path(temporary).resolve()
            from tests import test_review_vault_cli as review_vault_tests

            rv = review_vault_tests.ReviewVaultCliTests()
            if received:
                from tests.received_fixture import cli, make_received_fixture

                render_request, paths = make_received_fixture(root)
                cli("audit_bundle.py", "render-received", "--request", render_request)
                manifest, bundle_stage = paths["manifest"], paths["stage"]
                policy_path, review_root = paths["policy"], paths["vault"]
            else:
                manifest, bundle_stage, policy_path, review_root = rv.prepare_bundle(root)
            apply_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="review-apply", allow_write=True)
            code, applied = rv.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, applied["status"]), (0, "complete"), applied)

            package_dir = review_root / "audit-packages" / "review"
            package_dir.mkdir(parents=True, exist_ok=True)
            decision_path = package_dir / "decision.json"
            config_path = package_dir / "reviewer-config.json"
            evidence_path = package_dir / "review-note.txt"
            evidence_path.write_text("Synthetic hold rationale for the test fixture.\n", encoding="utf-8")

            bundle = json.loads((bundle_stage.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
            packages = bundle["packages"]
            self.assertEqual(len(packages), 1)
            package = packages[0]
            scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                           for item in package["items"]]
            scope_payload = {"package_id": package["stable_id"], "package_version": package["package_version"],
                             "items": scope_items}
            reviewer_id = "synthetic-reviewer"
            timestamp = datetime.now(timezone.utc).isoformat()
            decision = {
                "schema_version": "1.0", "submission_id": "hold-submission-001",
                "reviewer_id": reviewer_id, "submitted_at": timestamp,
                "job_id": bundle["job_id"],
                "input_identity": bundle["input_identity"],
                "standard_id": bundle["standard_id"], "edition": bundle["edition"],
                "source_sha256": bundle["source_sha256"],
                "package_id": package["stable_id"], "package_version": package["package_version"],
                "topic": package["topic"], "scope_items": scope_items,
                "scope_sha256": hashlib.sha256((json.dumps(scope_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")).hexdigest(),
                "quality_epoch": bundle["quality_epoch"],
                "exception_dispositions": [
                    {"exception_id": item["exception_id"], "content_sha256": item["content_sha256"],
                     "disposition": "hold"} for item in package["exceptions"]],
                "decision": "hold", "reviewer_roles": ["package_review"],
                "approval_evidence": [{"path": "audit-packages/review/review-note.txt",
                    "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest()}],
                "evidence_kind": "test_only",
            }
            config = {
                "schema_version": "1.0", "reviewer_id": reviewer_id, "display_name": "Synthetic reviewer",
                "evidence_kind": "test_only", "authorized_roles": ["package_review"],
                "authorized_scope": {"standard_id": bundle["standard_id"],
                    "edition": bundle["edition"], "topic": package["topic"],
                    "package_id": package["stable_id"]},
                "required_extra_roles": [], "config_evidence": [],
            }
            decision_path.write_text(json.dumps(decision, ensure_ascii=False), encoding="utf-8")
            config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

            verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                              stage_id="review-verify")
            verify_data = json.loads(verify_request.read_text(encoding="utf-8"))
            verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "review-apply" / "stage-manifest.json")
            verify_data["decision_relative_paths"] = [
                "review/decision.json", "review/reviewer-config.json", "review/review-note.txt"]
            verify_request.write_text(json.dumps(verify_data), encoding="utf-8")
            code, verified = rv.controlled_invoke("verify", verify_request, review_root)
            self.assertEqual((code, verified["status"]), (0, "complete"), verified)
            verify_stage = manifest.parent / "workflow-stages" / "review-verify" / "stage-manifest.json"

            request = root / "package-submit-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "package-hold",
                "bundle_stage_manifest_path": str(bundle_stage),
                "review_vault_verify_stage_manifest_path": str(verify_stage),
                "decision_path": str(decision_path), "reviewer_config_path": str(config_path),
                "allow_controlled_test": True,
            }), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual((output["status"], output["code"]), ("complete", "held"))

            status_result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "status", "--request", str(request)],
                                           cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(status_result.returncode, 0, status_result.stdout + status_result.stderr)
            status_output = json.loads(status_result.stdout)
            self.assertEqual((status_output["status"], status_output["code"]), ("complete", "held"))
            self.assertIn(str(manifest.parent / "workflow-stages" / "package-hold" / "stage-manifest.json"),
                          status_output["output_files"])

            stage_dir = manifest.parent / "workflow-stages" / "package-hold"
            submission = json.loads((stage_dir / "submission.json").read_text(encoding="utf-8"))
            ledger = json.loads((stage_dir / "ledger.json").read_text(encoding="utf-8"))
            self.assertEqual(submission["decision"], "hold")
            self.assertEqual(submission["status"], "held")
            self.assertEqual(submission["scope_items"], scope_items)
            self.assertEqual(len(ledger["events"]), 1)
            self.assertEqual(ledger["events"][0]["submission_id"], "hold-submission-001")
            self.assertNotEqual(submission["status"], "accepted")
            self.assertFalse(any("signer" in key.casefold() for item in submission.get("scope_items", [])
                                 for key in item))
            submission_bytes = (stage_dir / "submission.json").read_bytes()
            ledger_bytes = (stage_dir / "ledger.json").read_bytes()
            replay = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(request)],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(replay.returncode, 0, replay.stdout + replay.stderr)
            replay_output = json.loads(replay.stdout)
            self.assertEqual((replay_output["status"], replay_output["code"]), ("complete", "held"))
            self.assertTrue(all(Path(path).is_absolute() and Path(path).is_file()
                                for path in replay_output["output_files"]))
            self.assertEqual((stage_dir / "submission.json").read_bytes(), submission_bytes)
            self.assertEqual((stage_dir / "ledger.json").read_bytes(), ledger_bytes)
            moved_request = json.loads(request.read_text(encoding="utf-8"))
            moved_request["stage_id"] = "package-hold-replayed"
            moved_request_path = root / "package-submit-replay-request.json"
            moved_request_path.write_text(json.dumps(moved_request), encoding="utf-8")
            moved_replay = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(moved_request_path)],
                                          cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(moved_replay.returncode, 0, moved_replay.stdout + moved_replay.stderr)
            moved_output = json.loads(moved_replay.stdout)
            self.assertEqual((moved_output["status"], moved_output["code"]), ("complete", "held"))
            self.assertFalse((manifest.parent / "workflow-stages" / "package-hold-replayed").exists())
            self.assertEqual((stage_dir / "ledger.json").read_bytes(), ledger_bytes)

            second_dir = review_root / "audit-packages" / "review-second"
            second_dir.mkdir(parents=True)
            second_decision_path = second_dir / "decision.json"
            second_config_path = second_dir / "reviewer-config.json"
            second_evidence_path = second_dir / "review-note.txt"
            second_evidence_path.write_text("A separate synthetic hold observation.\n", encoding="utf-8")
            second_decision = dict(decision)
            second_decision["submission_id"] = "hold-submission-002"
            second_decision["submitted_at"] = datetime.now(timezone.utc).isoformat()
            second_decision["approval_evidence"] = [{"path": "audit-packages/review-second/review-note.txt",
                "sha256": hashlib.sha256(second_evidence_path.read_bytes()).hexdigest()}]
            second_decision_path.write_text(json.dumps(second_decision, ensure_ascii=False), encoding="utf-8")
            second_config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

            second_verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                     stage_id="review-verify-second")
            second_verify_data = json.loads(second_verify_request.read_text(encoding="utf-8"))
            second_verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "review-apply" / "stage-manifest.json")
            second_verify_data["decision_relative_paths"] = [
                "review/decision.json", "review/reviewer-config.json", "review/review-note.txt",
                "review-second/decision.json", "review-second/reviewer-config.json", "review-second/review-note.txt"]
            second_verify_request.write_text(json.dumps(second_verify_data), encoding="utf-8")
            second_verify_code, second_verified = rv.controlled_invoke("verify", second_verify_request, review_root)
            self.assertEqual((second_verify_code, second_verified["status"]), (0, "complete"), second_verified)
            second_request_data = json.loads(request.read_text(encoding="utf-8"))
            second_request_data.update({"stage_id": "aa-package-hold-second",
                "review_vault_verify_stage_manifest_path": str(
                    manifest.parent / "workflow-stages" / "review-verify-second" / "stage-manifest.json"),
                "decision_path": str(second_decision_path), "reviewer_config_path": str(second_config_path)})
            second_request = root / "package-submit-second-request.json"
            second_request.write_text(json.dumps(second_request_data), encoding="utf-8")
            writer_lock = manifest.parent / "workflow-stages" / ".package-review.write.lock"
            writer_lock.parent.mkdir(parents=True, exist_ok=True)
            lock_bytes = b"interrupted package-review writer; retain for manual inspection\n"
            writer_lock.write_bytes(lock_bytes)
            locked_submit = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(second_request)],
                                           cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(locked_submit.returncode, 4, locked_submit.stdout + locked_submit.stderr)
            self.assertEqual(json.loads(locked_submit.stdout)["code"], "package_review_lock_held")
            self.assertTrue(writer_lock.is_file())
            self.assertEqual(writer_lock.read_bytes(), lock_bytes)
            self.assertFalse((manifest.parent / "workflow-stages" / "aa-package-hold-second").exists())
            writer_lock.unlink()
            second_submit = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(second_request)],
                                           cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(second_submit.returncode, 0, second_submit.stdout + second_submit.stderr)
            second_stage_dir = manifest.parent / "workflow-stages" / "aa-package-hold-second"
            second_submission = json.loads((second_stage_dir / "submission.json").read_text(encoding="utf-8"))
            second_ledger = json.loads((second_stage_dir / "ledger.json").read_text(encoding="utf-8"))
            self.assertEqual([item["submission_id"] for item in second_ledger["events"]],
                             ["hold-submission-001", "hold-submission-002"])
            self.assertEqual(second_ledger["events"][0], submission)
            self.assertEqual(second_ledger["events"][1], second_submission)
            self.assertEqual((stage_dir / "ledger.json").read_bytes(), ledger_bytes)

            replay_after_append_data = json.loads(request.read_text(encoding="utf-8"))
            replay_after_append_data["stage_id"] = "package-hold-replay-after-append"
            replay_after_append_request = root / "package-submit-replay-after-append.json"
            replay_after_append_request.write_text(json.dumps(replay_after_append_data), encoding="utf-8")
            replay_after_append = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(replay_after_append_request)],
                                                 cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(replay_after_append.returncode, 0,
                             replay_after_append.stdout + replay_after_append.stderr)
            first_paths = json.loads(replay_after_append.stdout)["output_files"]
            self.assertIn(str(stage_dir / "submission.json"), first_paths)
            self.assertFalse((manifest.parent / "workflow-stages" / "package-hold-replay-after-append").exists())

            conflict_dir = review_root / "audit-packages" / "review-conflict"
            conflict_dir.mkdir()
            conflict_decision_path = conflict_dir / "decision.json"
            conflict_evidence_path = conflict_dir / "review-note.txt"
            conflict_evidence_path.write_text("Changed synthetic evidence for conflict testing.\n", encoding="utf-8")
            conflict_decision = dict(decision)
            conflict_decision["submitted_at"] = datetime.now(timezone.utc).isoformat()
            conflict_decision["approval_evidence"] = [{"path": "audit-packages/review-conflict/review-note.txt",
                "sha256": hashlib.sha256(conflict_evidence_path.read_bytes()).hexdigest()}]
            conflict_decision_path.write_text(json.dumps(conflict_decision, ensure_ascii=False), encoding="utf-8")
            conflict_verify_request = rv.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                        stage_id="review-verify-conflict")
            conflict_verify_data = json.loads(conflict_verify_request.read_text(encoding="utf-8"))
            conflict_verify_data["transaction_stage_manifest_path"] = str(
                manifest.parent / "workflow-stages" / "review-apply" / "stage-manifest.json")
            conflict_verify_data["decision_relative_paths"] = [
                "review/decision.json", "review/reviewer-config.json", "review/review-note.txt",
                "review-second/decision.json", "review-second/reviewer-config.json", "review-second/review-note.txt",
                "review-conflict/decision.json", "review-conflict/review-note.txt"]
            conflict_verify_request.write_text(json.dumps(conflict_verify_data), encoding="utf-8")
            conflict_verify_code, conflict_verified = rv.controlled_invoke("verify", conflict_verify_request, review_root)
            self.assertEqual((conflict_verify_code, conflict_verified["status"]), (0, "complete"), conflict_verified)
            conflict_request_data = json.loads(request.read_text(encoding="utf-8"))
            conflict_request_data.update({"stage_id": "package-hold-conflict",
                "review_vault_verify_stage_manifest_path": str(
                    manifest.parent / "workflow-stages" / "review-verify-conflict" / "stage-manifest.json"),
                "decision_path": str(conflict_decision_path)})
            conflict_request = root / "package-submit-conflict-request.json"
            conflict_request.write_text(json.dumps(conflict_request_data), encoding="utf-8")
            ledger_before_conflict = (second_stage_dir / "ledger.json").read_bytes()
            conflict_submit = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "submit", "--request", str(conflict_request)],
                                             cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(conflict_submit.returncode, 4, conflict_submit.stdout + conflict_submit.stderr)
            self.assertEqual(json.loads(conflict_submit.stdout)["status"], "conflict")
            self.assertFalse((manifest.parent / "workflow-stages" / "package-hold-conflict").exists())
            self.assertEqual((second_stage_dir / "ledger.json").read_bytes(), ledger_before_conflict)


if __name__ == "__main__":
    unittest.main(verbosity=2)
