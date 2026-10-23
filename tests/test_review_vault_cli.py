"""Public CLI behavior for isolated review-Vault transactions."""

from __future__ import annotations

import json
import hashlib
import os
import contextlib
import io
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "review_vault.py"


class ReviewVaultCliTests(unittest.TestCase):
    def invoke(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-X", "utf8", str(CLI), *args], cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8")

    def test_public_cli_exposes_plan_apply_verify_and_rollback(self) -> None:
        result = self.invoke("--help")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for command in ("plan", "apply", "verify", "rollback"):
            self.assertIn(command, result.stdout)

    def test_plan_rejects_unknown_request_fields_with_workflow_status(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_review_vault_request_", dir=ROOT / "tests") as temporary:
            request = Path(temporary) / "request.json"
            request.write_text(json.dumps({"schema_version": "1.0", "unexpected": True}), encoding="utf-8")
            result = self.invoke("plan", "--request", str(request))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "status": "rejected", "code": "invalid_request_schema", "output_files": [],
            "next_steps": ["Correct the request fields and retry."],
        })

    def prepare_bundle(self, root: Path) -> tuple[Path, Path, Path, Path]:
        review_root = root / "review-vault"
        review_root.mkdir()
        from tests import test_sampling_cli
        from tests.test_audit_bundle_cli import AuditBundleCliTests
        from tests.workflow_fixtures import text_pdf_pages

        job_fixture = test_sampling_cli.review_fixture.job_fixture.JobPreflightCliTests
        original_prepare = job_fixture.prepare

        def prepare_with_review_root(instance, fixture_root: Path, job_id: str = "JOB-001"):
            source, jobs, request, pdf_bytes = original_prepare(instance, fixture_root, job_id)
            request_data = json.loads(request.read_text(encoding="utf-8"))
            policy_path = Path(request_data["policy_path"])
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
            policy["review_vault_roots"] = [str(review_root)]
            policy_path.write_text(json.dumps(policy), encoding="utf-8")
            return source, jobs, request, pdf_bytes

        pages: list[list[tuple[int, str]]] = [[]]

        class SyntheticCanvas:
            def __init__(self, path: str, *, pagesize: tuple[int, int]):
                self.path = Path(path)

            def drawString(self, x: int, y: int, text: str) -> None:
                pages[-1].append((y, text))

            def showPage(self) -> None:
                pages.append([])

            def save(self) -> None:
                content = [[text for _, text in sorted(page, reverse=True)] for page in pages]
                while content and not content[-1]:
                    content.pop()
                self.path.write_bytes(text_pdf_pages(content))

        reportlab = types.ModuleType("reportlab")
        pdfgen = types.ModuleType("reportlab.pdfgen")
        pdfgen.canvas = types.SimpleNamespace(Canvas=SyntheticCanvas)
        reportlab.pdfgen = pdfgen
        with patch.dict("sys.modules", {"reportlab": reportlab, "reportlab.pdfgen": pdfgen}), \
                patch.object(job_fixture, "prepare", prepare_with_review_root):
            manifest, articles, requirements, sampling = AuditBundleCliTests().prepare_bundle_inputs(root)

        bundle_request = root / "bundle-request.json"
        bundle_request.write_text(json.dumps({
            "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "bundle-for-review-vault",
            "articles_stage_manifest_path": str(articles),
            "requirements_stage_manifest_paths": [str(requirements)],
            "sampling_stage_manifest_path": str(sampling), "allow_controlled_test": True,
        }), encoding="utf-8")
        audit = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "audit_bundle.py"),
            "render", "--request", str(bundle_request)], cwd=ROOT, capture_output=True,
            text=True, encoding="utf-8")
        self.assertEqual(audit.returncode, 0, audit.stdout + audit.stderr)
        bundle_stage = manifest.parent / "workflow-stages" / "bundle-for-review-vault" / "stage-manifest.json"
        policy_path = Path(json.loads(manifest.read_text(encoding="utf-8"))["policy_path"])
        return manifest, bundle_stage, policy_path, review_root

    def review_request(self, root: Path, manifest: Path, bundle_stage: Path, policy_path: Path,
                       review_root: Path, *, stage_id: str = "review-plan", allow_write: bool = False) -> Path:
        request = root / f"{stage_id}-request.json"
        request.write_text(json.dumps({
            "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
            "bundle_stage_manifest_path": str(bundle_stage), "policy_path": str(policy_path),
            "review_vault_root": str(review_root), "target_scope": "audit-packages",
            "vault_name": "ControlledReview", "obsidian_executable": "controlled-obsidian",
            "allow_write": allow_write, "allow_controlled_test": True,
        }), encoding="utf-8")
        return request

    def controlled_invoke(self, command: str, request: Path, review_root: Path, *,
                          fail_cli: bool = False, bundle_error: Exception | None = None) -> tuple[int, dict]:
        import sys
        sys.path.insert(0, str(ROOT / "scripts"))
        import review_vault
        def fake_cli(args, **kwargs):
            if fail_cli:
                raise AssertionError("CLI must not be called during immutable stage replay or blocked gate.")
            if args[-1] == "help":
                return types.SimpleNamespace(returncode=0, stdout="read vault info", stderr="")
            if args[-1] == "info":
                return types.SimpleNamespace(returncode=0, stdout=str(review_root), stderr="")
            relative = args[-1].removeprefix("path=")
            return types.SimpleNamespace(returncode=0, stdout=(review_root / Path(*relative.split("/"))).read_bytes(), stderr=b"")

        stdout = io.StringIO()
        with patch.object(review_vault.subprocess, "run", side_effect=fake_cli), \
                patch.object(review_vault, "load_bundle_stage", side_effect=bundle_error) if bundle_error else contextlib.nullcontext(), \
                contextlib.redirect_stdout(stdout):
            exit_code = review_vault.main([command, "--request", str(request)])
        return exit_code, json.loads(stdout.getvalue())

    def resign_stage_output(self, stage_path: Path, output_name: str, value: dict) -> None:
        import workflow_contract
        output_path = stage_path.parent / output_name
        output_path.write_bytes(workflow_contract.canonical_json(value))
        stage = json.loads(stage_path.read_text(encoding="utf-8"))
        output = next(item for item in stage["outputs"] if item["path"] == output_name)
        output["sha256"] = hashlib.sha256(output_path.read_bytes()).hexdigest()
        stage["manifest_sha256"] = workflow_contract.workflow_stage_sha256(stage)
        stage_path.write_bytes(workflow_contract.canonical_json(stage))

    def test_plan_writes_diff_report_in_job_and_does_not_write_review_vault(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_review_vault_plan_", dir=ROOT / "tests") as temporary:
            root = Path(temporary)
            manifest, bundle_stage, policy_path, review_root = self.prepare_bundle(root)
            request = self.review_request(root, manifest, bundle_stage, policy_path, review_root)
            result = self.invoke("plan", "--request", str(request))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            stdout = json.loads(result.stdout)
            self.assertEqual((stdout["status"], stdout["code"]), ("complete", "plan_ready"))
            plan_path = manifest.parent / "workflow-stages" / "review-plan" / "plan-report.json"
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertTrue(plan["test_only"])
            self.assertTrue(plan["files"])
            self.assertTrue(all(item["action"] == "create" for item in plan["files"]))
            self.assertEqual(list(review_root.iterdir()), [])

    def test_apply_creates_only_staged_files_and_commits_transaction_after_cli_readback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_review_vault_apply_", dir=ROOT / "tests") as temporary:
            root = Path(temporary)
            manifest, bundle_stage, policy_path, review_root = self.prepare_bundle(root)
            request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                          stage_id="review-apply", allow_write=True)
            code, stdout = self.controlled_invoke("apply", request, review_root)
            self.assertEqual((code, stdout["status"], stdout["code"]), (0, "complete", "apply_complete"))
            apply_dir = manifest.parent / "workflow-stages" / "review-apply"
            transaction = json.loads((apply_dir / "transaction-manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(transaction["test_only"])
            self.assertEqual(transaction["state"], "committed")
            import review_vault
            loaded = review_vault.load_review_vault_transaction(apply_dir / "stage-manifest.json", allow_controlled_test=True)
            self.assertEqual(loaded["transaction"]["transaction_id"], transaction["transaction_id"])
            self.assertEqual(hashlib.sha256(loaded["journal_path"].read_bytes()).hexdigest(), transaction["journal_sha256"])
            copied = [path for path in review_root.rglob("*") if path.is_file()]
            self.assertEqual(len(copied), len(transaction["files"]))
            self.assertTrue(all(hashlib.sha256((review_root / item["path"]).read_bytes()).hexdigest() == item["sha256"]
                                for item in transaction["files"]))
            code2, replay = self.controlled_invoke("apply", request, review_root)
            self.assertEqual((code2, replay["status"], replay["code"]), (0, "complete", "apply_complete"))
            replayed = json.loads((apply_dir / "transaction-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(replayed["transaction_id"], transaction["transaction_id"])
            self.assertEqual(list((manifest.parent / "review-vault-transactions").glob("*.jsonl")), [loaded["journal_path"]])

    def test_apply_rejects_different_request_for_existing_stage_before_vault_write(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_review_vault_stage_reuse_", dir=ROOT / "tests") as temporary:
            root = Path(temporary)
            manifest, bundle_stage, policy_path, review_root = self.prepare_bundle(root)
            request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                          stage_id="review-same-id", allow_write=True)
            first_code, first_output = self.controlled_invoke("apply", request, review_root)
            self.assertEqual((first_code, first_output["status"]), (0, "complete"))
            before = {path.relative_to(review_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in review_root.rglob("*") if path.is_file()}
            changed = json.loads(request.read_text(encoding="utf-8"))
            changed["target_scope"] = "different-scope"
            other = root / "other-request.json"
            other.write_text(json.dumps(changed), encoding="utf-8")
            code, output = self.controlled_invoke("apply", other, review_root)
            self.assertEqual((code, output["status"], output["code"]), (4, "conflict", "stage_request_conflict"))
            after = {path.relative_to(review_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                     for path in review_root.rglob("*") if path.is_file()}
            self.assertEqual(after, before)

    def test_apply_rejects_partial_existing_stage_before_vault_write(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_rvps_", dir=ROOT / "tests") as temporary:
            root = Path(temporary)
            manifest, bundle_stage, policy_path, review_root = self.prepare_bundle(root)
            request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                          stage_id="review-partial", allow_write=True)
            partial = manifest.parent / "workflow-stages" / "review-partial"
            partial.mkdir(parents=True)
            (partial / "partial.tmp").write_text("partial", encoding="utf-8")
            code, output = self.controlled_invoke("apply", request, review_root)
            self.assertEqual((code, output["status"], output["code"]), (4, "conflict", "stage_incomplete"))
            self.assertEqual(list(review_root.iterdir()), [])

    def test_transaction_loader_rejects_resigned_created_claim_for_preexisting_same_bytes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_review_vault_ownership_", dir=ROOT / "tests") as temporary:
            root = Path(temporary)
            manifest, bundle_stage, policy_path, review_root = self.prepare_bundle(root)
            import audit_bundle
            bundle = audit_bundle.load_bundle_stage(bundle_stage, allow_controlled_test=True)
            staged = sorted((item for key, item in bundle["files"].items() if key.startswith("staging/")), key=str)
            first_source = staged[0]
            source_path = Path(first_source)
            relative = source_path.relative_to(bundle_stage.parent / "staging")
            preexisting = review_root / "audit-packages" / relative
            preexisting.parent.mkdir(parents=True, exist_ok=True)
            preexisting.write_bytes(source_path.read_bytes())
            request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                          stage_id="review-owned", allow_write=True)
            code, output = self.controlled_invoke("apply", request, review_root)
            self.assertEqual((code, output["status"]), (0, "complete"))
            stage_dir = manifest.parent / "workflow-stages" / "review-owned"
            transaction_path = stage_dir / "transaction-manifest.json"
            stage_path = stage_dir / "stage-manifest.json"
            transaction = json.loads(transaction_path.read_text(encoding="utf-8"))
            owned = next(item for item in transaction["files"] if item["path"].endswith(relative.as_posix()))
            self.assertEqual(owned["action"], "same")
            owned["action"] = "created"
            transaction_bytes = json.dumps(transaction, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
            transaction_path.write_bytes(transaction_bytes)
            stage = json.loads(stage_path.read_text(encoding="utf-8"))
            output_record = next(item for item in stage["outputs"] if item["path"] == "transaction-manifest.json")
            output_record["sha256"] = hashlib.sha256(transaction_bytes).hexdigest()
            import workflow_contract
            stage["manifest_sha256"] = workflow_contract.workflow_stage_sha256(stage)
            stage_path.write_bytes(workflow_contract.canonical_json(stage))
            import review_vault
            with self.assertRaises(review_vault.ReviewVaultError):
                review_vault.load_review_vault_transaction(stage_path, allow_controlled_test=True)
            self.assertEqual(preexisting.read_bytes(), source_path.read_bytes())

    def test_verify_reads_user_decision_material_without_taking_ownership(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_review_vault_verify_", dir=ROOT / "tests") as temporary:
            root = Path(temporary)
            manifest, bundle_stage, policy_path, review_root = self.prepare_bundle(root)
            apply_request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                stage_id="review-apply", allow_write=True)
            code, applied = self.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, applied["status"]), (0, "complete"))
            decision = review_root / "audit-packages" / "review" / "decision.json"
            decision.parent.mkdir(parents=True)
            decision.write_text('{"decision":"accept"}', encoding="utf-8")
            verify_request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                 stage_id="review-verify")
            value = json.loads(verify_request.read_text(encoding="utf-8"))
            value["transaction_stage_manifest_path"] = str(manifest.parent / "workflow-stages" / "review-apply" / "stage-manifest.json")
            value["decision_relative_paths"] = ["review/decision.json"]
            verify_request.write_text(json.dumps(value), encoding="utf-8")
            code, verified = self.controlled_invoke("verify", verify_request, review_root)
            self.assertEqual((code, verified["status"]), (0, "complete"))
            report_path = manifest.parent / "workflow-stages" / "review-verify" / "verify-report.json"
            original_report_bytes = report_path.read_bytes()
            report = json.loads(original_report_bytes)
            code, replay = self.controlled_invoke("verify", verify_request, review_root, fail_cli=True)
            self.assertEqual((code, replay["status"], replay["code"]), (0, "complete", "verify_complete"))
            self.assertEqual(report_path.read_bytes(), original_report_bytes)
            changed_request = json.loads(verify_request.read_text(encoding="utf-8"))
            changed_request["decision_relative_paths"] = ["review/another-decision.json"]
            other_request = root / "other-verify-request.json"
            other_request.write_text(json.dumps(changed_request), encoding="utf-8")
            code, conflict = self.controlled_invoke("verify", other_request, review_root, fail_cli=True)
            self.assertEqual((code, conflict["status"], conflict["code"]), (4, "conflict", "stage_request_conflict"))
            self.assertEqual(report_path.read_bytes(), original_report_bytes)
            self.assertEqual(report["user_materials"][0]["file_sha256"], hashlib.sha256(decision.read_bytes()).hexdigest())
            import review_vault
            verify_stage_path = manifest.parent / "workflow-stages" / "review-verify" / "stage-manifest.json"
            loaded = review_vault.load_review_vault_verify_stage(verify_stage_path, allow_controlled_test=True)
            self.assertEqual(loaded["user_materials"][0]["relative_path"], "audit-packages/review/decision.json")
            decision.write_text('{"decision":"changed"}', encoding="utf-8")
            with self.assertRaises(review_vault.ReviewVaultError):
                review_vault.load_review_vault_verify_stage(verify_stage_path, allow_controlled_test=True)
            self.assertFalse(any(item["path"].endswith("decision.json") for item in json.loads(
                (manifest.parent / "workflow-stages" / "review-apply" / "transaction-manifest.json").read_text(encoding="utf-8"))["files"]))

    def test_quality_pause_blocks_apply_and_verify_without_vault_mutation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_rvpaused_", dir=ROOT / "tests") as temporary:
            root = Path(temporary)
            manifest, bundle_stage, policy_path, review_root = self.prepare_bundle(root)
            from workflow_contract import WorkflowError
            request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                          stage_id="review-apply", allow_write=True)
            code, blocked = self.controlled_invoke("apply", request, review_root,
                bundle_error=WorkflowError("quality_paused", "quality gate is paused"))
            self.assertEqual((code, blocked["status"], blocked["code"]), (2, "blocked", "quality_paused"))
            self.assertEqual(list(review_root.iterdir()), [])
            for error_code in ("stage_conflict", "stage_input_changed", "stale"):
                code, conflict = self.controlled_invoke("apply", request, review_root,
                    bundle_error=WorkflowError(error_code, "upstream evidence changed"))
                self.assertEqual((code, conflict["status"], conflict["code"]), (4, "conflict", error_code))
                self.assertEqual(list(review_root.iterdir()), [])
            request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                          stage_id="review-apply-ok", allow_write=True)
            self.assertEqual(self.controlled_invoke("apply", request, review_root)[0], 0)
            verify_request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                 stage_id="review-verify")
            verify_data = json.loads(verify_request.read_text(encoding="utf-8"))
            verify_data["transaction_stage_manifest_path"] = str(manifest.parent / "workflow-stages" / "review-apply-ok" / "stage-manifest.json")
            verify_request.write_text(json.dumps(verify_data), encoding="utf-8")
            before = {path.relative_to(review_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                      for path in review_root.rglob("*") if path.is_file()}
            code, blocked = self.controlled_invoke("verify", verify_request, review_root,
                bundle_error=WorkflowError("control_chain_invalid", "quality control chain is invalid"))
            self.assertEqual((code, blocked["status"], blocked["code"]), (2, "blocked", "control_chain_invalid"))
            after = {path.relative_to(review_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                     for path in review_root.rglob("*") if path.is_file()}
            self.assertEqual(after, before)

    def test_verify_loader_rejects_extra_or_omitted_proofs_and_changed_package_bytes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_rvproof_", dir=ROOT / "tests") as temporary:
            root = Path(temporary)
            manifest, bundle_stage, policy_path, review_root = self.prepare_bundle(root)
            apply_request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                stage_id="review-apply", allow_write=True)
            self.assertEqual(self.controlled_invoke("apply", apply_request, review_root)[0], 0)
            transaction = json.loads((manifest.parent / "workflow-stages" / "review-apply" / "transaction-manifest.json").read_text(encoding="utf-8"))
            decision = review_root / "audit-packages" / "review" / "decision.json"
            decision.parent.mkdir(parents=True)
            decision.write_text('{"decision":"accept"}', encoding="utf-8")
            verify_request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                 stage_id="review-verify")
            value = json.loads(verify_request.read_text(encoding="utf-8"))
            value["transaction_stage_manifest_path"] = str(manifest.parent / "workflow-stages" / "review-apply" / "stage-manifest.json")
            value["decision_relative_paths"] = ["review/decision.json"]
            verify_request.write_text(json.dumps(value), encoding="utf-8")
            self.assertEqual(self.controlled_invoke("verify", verify_request, review_root)[0], 0)
            import review_vault
            stage_path = manifest.parent / "workflow-stages" / "review-verify" / "stage-manifest.json"
            report_path = stage_path.parent / "verify-report.json"
            original = json.loads(report_path.read_text(encoding="utf-8"))
            staged_note = review_root / transaction["files"][0]["path"]
            staged_hash = hashlib.sha256(staged_note.read_bytes()).hexdigest()
            extra = dict(original["user_materials"][0])
            extra.update({"path": str(staged_note), "relative_path": transaction["files"][0]["path"],
                          "file_sha256": staged_hash, "readback_sha256": staged_hash})
            forged = dict(original)
            forged["user_materials"] = [*original["user_materials"], extra]
            self.resign_stage_output(stage_path, "verify-report.json", forged)
            with self.assertRaises(review_vault.ReviewVaultError):
                review_vault.load_review_vault_verify_stage(stage_path, allow_controlled_test=True)
            forged = dict(original)
            forged["user_materials"] = []
            self.resign_stage_output(stage_path, "verify-report.json", forged)
            with self.assertRaises(review_vault.ReviewVaultError):
                review_vault.load_review_vault_verify_stage(stage_path, allow_controlled_test=True)
            forged = dict(original)
            forged["files"] = forged["files"][1:]
            self.resign_stage_output(stage_path, "verify-report.json", forged)
            with self.assertRaises(review_vault.ReviewVaultError):
                review_vault.load_review_vault_verify_stage(stage_path, allow_controlled_test=True)
            self.resign_stage_output(stage_path, "verify-report.json", original)
            staged_note.write_bytes(b"modified audit draft")
            with self.assertRaises(review_vault.ReviewVaultError):
                review_vault.load_review_vault_verify_stage(stage_path, allow_controlled_test=True)

    def test_rollback_preserves_external_edit_and_reports_conflict(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tmp_review_vault_rollback_", dir=ROOT / "tests") as temporary:
            root = Path(temporary)
            manifest, bundle_stage, policy_path, review_root = self.prepare_bundle(root)
            apply_request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                stage_id="review-apply", allow_write=True)
            code, applied = self.controlled_invoke("apply", apply_request, review_root)
            self.assertEqual((code, applied["status"]), (0, "complete"))
            transaction = json.loads((manifest.parent / "workflow-stages" / "review-apply" / "transaction-manifest.json").read_text(encoding="utf-8"))
            edited = review_root / transaction["files"][0]["path"]
            edited.write_bytes(b"external edit")
            rollback_request = self.review_request(root, manifest, bundle_stage, policy_path, review_root,
                                                  stage_id="review-rollback", allow_write=True)
            value = json.loads(rollback_request.read_text(encoding="utf-8"))
            value["transaction_stage_manifest_path"] = str(manifest.parent / "workflow-stages" / "review-apply" / "stage-manifest.json")
            rollback_request.write_text(json.dumps(value), encoding="utf-8")
            code, rolled = self.controlled_invoke("rollback", rollback_request, review_root)
            self.assertEqual((code, rolled["status"], rolled["code"]), (4, "conflict", "rollback_external_modification"))
            self.assertEqual(edited.read_bytes(), b"external edit")
            for item in transaction["files"][1:]:
                self.assertFalse((review_root / item["path"]).exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
