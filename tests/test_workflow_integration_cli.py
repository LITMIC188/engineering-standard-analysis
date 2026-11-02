"""Public workflow CLI integration for a synthetic review-Vault transaction."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.workflow_integration_fixtures import prepare_review_bundle, prepare_package_submission, write_fake_obsidian


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "workflow.py"


class WorkflowIntegrationCliTests(unittest.TestCase):
    def test_workflow_inspects_cold_cache_entry_and_resumes_response_snapshot(self) -> None:
        from tests import test_workflow_cli as workflow_cli_tests
        from tests.workflow_fixtures import text_pdf_pages

        helper = workflow_cli_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        cold_path, source = helper.make_request(root)
        source.write_bytes(text_pdf_pages([["1 Scope", "A synthetic clause for cache inspection."]]))
        cold_request = json.loads(cold_path.read_text(encoding="utf-8"))
        cold_request["run_id"] = "cache-inspect-cold-001"
        cold_request["cache_mode"] = "read_write"
        cold_request["nodes"].append({
            "node_id": "extract-cold", "command_kind": "source_text", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "stage_id": "cache-inspect-text",
                        "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register",
                            "output_name": "manifest.json"}],
        })
        cold_path.write_text(json.dumps(cold_request), encoding="utf-8")
        helper.invoke("plan", cold_path, 0)
        cold = helper.invoke("run", cold_path, 0)
        cold_node = next(node for node in cold["nodes"] if node["node_id"] == "extract-cold")
        self.assertEqual((cold_node["status"], cold_node["cache_status"]), ("complete", "miss"), cold_node)

        manifest = root / "jobs" / "SYNTH-001" / "manifest.json"
        job_root = manifest.parent.parent
        policy_path = root / "policy.json"
        cache_root = job_root / "workflow-cache"
        cache_before = {path.name: path.read_bytes() for path in cache_root.glob("*.json")}
        self.assertEqual(len(cache_before), 1)

        inspect_input = json.loads(json.dumps(cold_request))
        inspect_input.update(run_id="cache-inspect-input-001", manifest_path=str(manifest), cache_mode="off")
        inspect_request_path = root / "workflow-cache-inspect-input.json"
        inspect_request_path.write_text(json.dumps({
            "schema_version": "1.0", "run_id": "cache-inspect-workflow-001",
            "job_root": str(job_root), "policy_path": str(policy_path),
            "manifest_path": str(manifest), "cache_mode": "off",
            "nodes": [{"node_id": "inspect", "command_kind": "workflow_cache_inspect", "depends_on": [],
                       "request": inspect_input, "input_refs": []}],
        }), encoding="utf-8")
        helper.invoke("plan", inspect_request_path, 0)
        inspected = helper.invoke("run", inspect_request_path, 0)
        self.assertEqual(inspected["status"], "complete", inspected)
        inspect_node = inspected["nodes"][0]
        self.assertEqual((inspect_node["status"], inspect_node["attempt"]), ("complete", 1), inspect_node)
        self.assertEqual(set(inspect_node["output_paths"]), {"response.json"}, inspect_node)
        self.assertNotIn("stage-manifest.json", inspect_node["output_paths"])
        self.assertFalse((manifest.parent / "workflow-stages" / "inspect").exists())
        response_path = Path(inspect_node["output_paths"]["response.json"])
        response_bytes = response_path.read_bytes()
        response = json.loads(response_bytes)
        self.assertEqual((response["status"], response["code"]), ("complete", "cache_inspected"))
        self.assertEqual(len(response["entries"]), 1)
        entry = response["entries"][0]
        self.assertEqual(entry["status"], "valid")
        self.assertEqual(entry["original_run_id"], cold_request["run_id"])
        self.assertEqual(entry["original_node_id"], "extract-cold")
        self.assertEqual(entry["original_elapsed_ms"], cold_node["adapter_elapsed_ms"])
        self.assertEqual(entry["output_paths"], cold_node["output_paths"])
        expected_hashes = {
            name: hashlib.sha256(Path(path).read_bytes()).hexdigest()
            for name, path in cold_node["output_paths"].items()
        }
        self.assertEqual(entry["output_sha256"], expected_hashes)

        completed_paths = dict(inspect_node["output_paths"])
        for command in ("status", "resume"):
            current = helper.invoke(command, inspect_request_path, 0)
            current_node = current["nodes"][0]
            self.assertEqual((current_node["status"], current_node["attempt"]), ("complete", 1), current_node)
            self.assertEqual(current_node["output_paths"], completed_paths)
            self.assertEqual(Path(current_node["output_paths"]["response.json"]).read_bytes(), response_bytes)
            self.assertEqual({path.name: path.read_bytes() for path in cache_root.glob("*.json")}, cache_before)

        cache_entry_path = next(cache_root.glob("*.json"))
        damaged_entry = json.loads(cache_entry_path.read_text(encoding="utf-8"))
        damaged_entry["manifest_sha256"] = "0" * 64
        cache_entry_path.write_text(json.dumps(damaged_entry), encoding="utf-8")
        for command in ("status", "resume"):
            stale = helper.invoke(command, inspect_request_path, 4)
            stale_node = stale["nodes"][0]
            self.assertEqual(stale_node["status"], "stale", stale_node)
            self.assertEqual(stale_node["output_paths"], completed_paths)
            self.assertEqual(Path(completed_paths["response.json"]).read_bytes(), response_bytes)

    def test_duplicate_submission_in_new_run_keeps_original_stage_and_evidence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-wf-package-replay-") as temporary:
            root = Path(temporary).resolve()
            prepared = prepare_package_submission(root)
            manifest = prepared["manifest"]
            original_stage_id = prepared["request"]["stage_id"]
            replay_stage_id = "workflow-package-submit-replay"

            def make_request(run_id: str, stage_id: str) -> Path:
                package_request = {**prepared["request"], "stage_id": stage_id}
                request_path = root / f"{run_id}-request.json"
                request_path.write_text(json.dumps({"schema_version": "1.0", "run_id": run_id,
                    "job_root": str(manifest.parent.parent), "manifest_path": str(manifest),
                    "policy_path": str(prepared["policy"]), "cache_mode": "off", "nodes": [
                        {"node_id": "submit", "command_kind": "package_review_submit", "depends_on": [],
                         "request": package_request, "input_refs": []}]}), encoding="utf-8")
                return request_path

            original_request = make_request("package-review-origin-001", original_stage_id)
            code, planned = self.invoke("plan", original_request)
            self.assertEqual((code, planned["status"]), (0, "complete"), planned)
            code, original = self.invoke("run", original_request)
            self.assertEqual((code, original["status"]), (0, "complete"), original)
            original_node = original["nodes"][0]
            self.assertEqual(original_node["status"], "complete", original_node)
            self.assertEqual(original_node["attempt"], 1)
            origin_paths = dict(original_node["output_paths"])
            origin_bytes = {name: Path(path).read_bytes() for name, path in origin_paths.items()}
            submission = json.loads(origin_bytes["submission.json"])
            ledger = json.loads(origin_bytes["ledger.json"])
            origin_stage = json.loads(origin_bytes["stage-manifest.json"])
            self.assertEqual(origin_stage["stage_id"], original_stage_id)
            self.assertEqual(ledger["events"], [submission])

            replay_request = make_request("package-review-replay-001", replay_stage_id)
            code, planned = self.invoke("plan", replay_request)
            self.assertEqual((code, planned["status"]), (0, "complete"), planned)
            code, replayed = self.invoke("run", replay_request)
            self.assertEqual((code, replayed["status"]), (0, "complete"), replayed)
            replay_node = replayed["nodes"][0]
            self.assertEqual(replay_node["status"], "complete", replay_node)
            self.assertEqual(replay_node["attempt"], 1)
            self.assertEqual(replay_node["output_paths"], origin_paths)
            self.assertFalse((manifest.parent / "workflow-stages" / replay_stage_id).exists())

            replay_bytes = {name: Path(path).read_bytes() for name, path in replay_node["output_paths"].items()}
            self.assertEqual(replay_bytes, origin_bytes)
            replay_submission = json.loads(replay_bytes["submission.json"])
            replay_ledger = json.loads(replay_bytes["ledger.json"])
            self.assertEqual(replay_submission, submission)
            self.assertEqual(replay_submission["submission_id"], prepared["decision"]["submission_id"])
            for field in ("reviewer_id", "submitted_at", "approval_evidence"):
                self.assertEqual(replay_submission[field], prepared["decision"][field])
            self.assertTrue(replay_submission["test_only"])
            self.assertEqual(replay_ledger["events"], [submission])
            for command in ("status", "resume"):
                code, current = self.invoke(command, replay_request)
                self.assertEqual((code, current["status"]), (0, "complete"), current)
                current_node = current["nodes"][0]
                self.assertEqual(current_node["attempt"], 1)
                self.assertEqual(current_node["output_paths"], origin_paths)
                self.assertEqual({name: Path(path).read_bytes()
                                  for name, path in current_node["output_paths"].items()}, origin_bytes)

    def test_workflow_submits_package_once_and_status_preserves_original_evidence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-wf-package-") as temporary:
            root = Path(temporary).resolve()
            prepared = prepare_package_submission(root)
            manifest = prepared["manifest"]
            request_path = root / "workflow-package.json"
            request_path.write_text(json.dumps({"schema_version": "1.0", "run_id": "package-review-001",
                "job_root": str(manifest.parent.parent), "manifest_path": str(manifest),
                "policy_path": str(prepared["policy"]), "cache_mode": "off", "nodes": [
                    {"node_id": "submit", "command_kind": "package_review_submit", "depends_on": [],
                     "request": prepared["request"], "input_refs": []},
                    {"node_id": "status", "command_kind": "package_review_status", "depends_on": ["submit"],
                     "request": prepared["request"], "input_refs": []}]}), encoding="utf-8")
            code, planned = self.invoke("plan", request_path)
            self.assertEqual((code, planned["status"]), (0, "complete"), planned)
            code, result = self.invoke("run", request_path)
            self.assertEqual((code, result["status"]), (0, "complete"), result)
            self.assertEqual([node["status"] for node in result["nodes"]], ["complete", "complete"])
            paths = {node["node_id"]: node["output_paths"] for node in result["nodes"]}
            self.assertEqual(paths["submit"], paths["status"])
            snapshots = {name: Path(path).read_bytes() for name, path in paths["submit"].items()}
            submission = json.loads(snapshots["submission.json"])
            ledger = json.loads(snapshots["ledger.json"])
            self.assertEqual(submission["status"], "accepted")
            self.assertTrue(submission["test_only"])
            for field in ("reviewer_id", "submitted_at", "scope_items", "approval_evidence"):
                self.assertEqual(submission[field], prepared["decision"][field])
            self.assertEqual(ledger["events"], [submission])
            for command in ("status", "resume"):
                code, replay = self.invoke(command, request_path)
                self.assertEqual((code, replay["status"]), (0, "complete"), replay)
                self.assertEqual({node["node_id"]: node["output_paths"] for node in replay["nodes"]}, paths)
                self.assertEqual([node["attempt"] for node in replay["nodes"]], [1, 1])
                self.assertEqual({name: Path(path).read_bytes() for name, path in paths["submit"].items()}, snapshots)

    def invoke(self, command: str, request_path: Path) -> tuple[int, dict]:
        result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), command, "--request", str(request_path)],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError:
            self.fail(f"workflow {command} returned invalid JSON: {result.stdout}\n{result.stderr}")
        return result.returncode, payload

    def test_workflow_runs_review_vault_plan_apply_verify_and_resumes_without_reapplying(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-wf-vault-") as temporary:
            root = Path(temporary).resolve()
            manifest, bundle_stage, policy_path, review_root = prepare_review_bundle(root)
            vault_name = "Controlled Review"
            executable, fake_log = write_fake_obsidian(root, review_root, vault_name)

            def vault_request(stage_id: str, allow_write: bool) -> dict:
                return {
                    "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
                    "bundle_stage_manifest_path": str(bundle_stage), "policy_path": str(policy_path),
                    "review_vault_root": str(review_root), "target_scope": "audit-packages",
                    "vault_name": vault_name, "obsidian_executable": str(executable),
                    "allow_write": allow_write, "allow_controlled_test": True,
                }

            request_path = root / "workflow-request.json"
            request_path.write_text(json.dumps({
                "schema_version": "1.0", "run_id": "vault-positive-001", "job_root": str(manifest.parent.parent),
                "manifest_path": str(manifest), "policy_path": str(policy_path), "cache_mode": "off",
                "nodes": [
                    {"node_id": "plan", "command_kind": "review_vault_plan", "depends_on": [],
                     "request": vault_request("workflow-vault-plan", False), "input_refs": []},
                    {"node_id": "apply", "command_kind": "review_vault_apply", "depends_on": ["plan"],
                     "request": vault_request("workflow-vault-apply", True), "input_refs": []},
                    {"node_id": "verify", "command_kind": "review_vault_verify", "depends_on": ["apply"],
                     "request": vault_request("workflow-vault-verify", False),
                     "input_refs": [{"target_field": "/transaction_stage_manifest_path", "node_id": "apply",
                                     "output_name": "stage-manifest.json"}]},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            code, planned = self.invoke("plan", request_path)
            self.assertEqual((code, planned["status"]), (0, "complete"), planned)
            code, ran = self.invoke("run", request_path)
            self.assertEqual(code, 0, ran)
            self.assertEqual(ran["status"], "complete", ran)
            self.assertEqual([node["status"] for node in ran["nodes"]], ["complete"] * 3, ran)
            submitted_paths = {node["node_id"]: dict(node["output_paths"]) for node in ran["nodes"]}
            submitted_bytes = {
                node_id: {name: Path(path).read_bytes() for name, path in paths.items()}
                for node_id, paths in submitted_paths.items()
            }
            submitted_attempts = {node["node_id"]: node["attempt"] for node in ran["nodes"]}
            for node in ran["nodes"]:
                self.assertIn("stage-manifest.json", node["output_paths"], node)
                self.assertEqual(node["attempt"], 1, node)
            apply_node = next(node for node in ran["nodes"] if node["node_id"] == "apply")
            transaction_path = Path(apply_node["output_paths"]["transaction-manifest.json"])
            transaction = json.loads(transaction_path.read_text(encoding="utf-8"))
            self.assertEqual(transaction["state"], "committed")
            self.assertTrue(transaction["test_only"])
            files_before = {
                item["path"]: (review_root / Path(*item["path"].split("/"))).read_bytes()
                for item in transaction["files"]
            }
            self.assertTrue(files_before)
            for item in transaction["files"]:
                actual = files_before[item["path"]]
                self.assertEqual(hashlib.sha256(actual).hexdigest(), item["sha256"])

            invocations_before = fake_log.read_bytes()
            self.assertIn(b"read", invocations_before)
            verify_code, status = self.invoke("status", request_path)
            self.assertEqual((verify_code, status["status"]), (0, "complete"), status)
            resume_code, resumed = self.invoke("resume", request_path)
            self.assertEqual((resume_code, resumed["status"]), (0, "complete"), resumed)
            for response in (status, resumed):
                by_node = {node["node_id"]: node for node in response["nodes"]}
                self.assertEqual({node_id: node["output_paths"] for node_id, node in by_node.items()},
                                 submitted_paths)
                self.assertEqual({node_id: node["attempt"] for node_id, node in by_node.items()},
                                 submitted_attempts)
                self.assertEqual({node_id: {name: Path(path).read_bytes()
                                            for name, path in node["output_paths"].items()}
                                  for node_id, node in by_node.items()}, submitted_bytes)
            self.assertEqual(fake_log.read_bytes(), invocations_before)
            self.assertEqual({relative: (review_root / Path(*relative.split("/"))).read_bytes()
                              for relative in files_before}, files_before)

    def test_workflow_rejects_unauthorized_and_production_vault_apply_without_writes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-wf-vault-deny-") as temporary:
            root = Path(temporary).resolve()
            manifest, bundle_stage, policy_path, review_root = prepare_review_bundle(root)
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
            production_root = Path(policy["production_roots"][0]).resolve()
            production_root.mkdir(parents=True, exist_ok=True)
            vault_name = "Controlled Review"
            executable, fake_log = write_fake_obsidian(root, review_root, vault_name)

            def vault_snapshot(target: Path) -> dict[str, bytes]:
                return {path.relative_to(target).as_posix(): path.read_bytes()
                        for path in target.rglob("*") if path.is_file()}

            def exercise_rejection(run_id: str, stage_id: str, target_root: Path, allow_write: bool,
                                   expected_exit: int, expected_workflow_status: str,
                                   expected_node_status: str, expected_code: str) -> None:
                request_path = root / f"{run_id}-request.json"
                request_path.write_text(json.dumps({
                    "schema_version": "1.0", "run_id": run_id,
                    "job_root": str(manifest.parent.parent), "manifest_path": str(manifest),
                    "policy_path": str(policy_path), "cache_mode": "off",
                    "nodes": [{
                        "node_id": "apply", "command_kind": "review_vault_apply", "depends_on": [],
                        "request": {
                            "schema_version": "1.0", "manifest_path": str(manifest),
                            "stage_id": stage_id, "bundle_stage_manifest_path": str(bundle_stage),
                            "policy_path": str(policy_path), "review_vault_root": str(target_root),
                            "target_scope": "audit-packages", "vault_name": vault_name,
                            "obsidian_executable": str(executable), "allow_write": allow_write,
                            "allow_controlled_test": True,
                        },
                        "input_refs": [],
                    }],
                }, ensure_ascii=False), encoding="utf-8")

                planned_code, planned = self.invoke("plan", request_path)
                self.assertEqual((planned_code, planned["status"]), (0, "complete"), planned)
                vaults_before = {str(path): vault_snapshot(path) for path in (review_root, production_root)}
                fake_log_before = fake_log.read_bytes() if fake_log.exists() else None
                run_code, result = self.invoke("run", request_path)
                self.assertEqual(run_code, expected_exit, result)
                self.assertEqual(result["status"], expected_workflow_status, result)
                node = next(item for item in result["nodes"] if item["node_id"] == "apply")
                self.assertEqual((node["status"], node["code"]), (expected_node_status, expected_code), node)
                self.assertEqual({str(path): vault_snapshot(path) for path in (review_root, production_root)},
                                 vaults_before)
                fake_log_after = fake_log.read_bytes() if fake_log.exists() else None
                self.assertEqual(fake_log_after, fake_log_before)

            exercise_rejection("vault-denied-write-001", "vault-denied-write-apply", review_root, False,
                               2, "blocked", "blocked", "write_not_authorized")
            exercise_rejection("vault-denied-production-001", "vault-denied-production-apply", production_root, True,
                               3, "failed", "failed", "review_root_not_allowed")

    def test_workflow_rolls_back_owned_vault_files_and_preserves_preexisting_files_then_resumes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-wf-vault-rollback-") as temporary:
            root = Path(temporary).resolve()
            manifest, bundle_stage, policy_path, review_root = prepare_review_bundle(root)
            vault_name = "Controlled Review"
            executable, fake_log = write_fake_obsidian(root, review_root, vault_name)
            preexisting_source = bundle_stage.parent / "staging" / "index.md"
            preexisting_path = review_root / "audit-packages" / "index.md"
            preexisting_path.parent.mkdir(parents=True)
            preexisting_bytes = preexisting_source.read_bytes()
            preexisting_path.write_bytes(preexisting_bytes)

            def vault_request(stage_id: str, allow_write: bool) -> dict:
                return {
                    "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
                    "bundle_stage_manifest_path": str(bundle_stage), "policy_path": str(policy_path),
                    "review_vault_root": str(review_root), "target_scope": "audit-packages",
                    "vault_name": vault_name, "obsidian_executable": str(executable),
                    "allow_write": allow_write, "allow_controlled_test": True,
                }

            request_path = root / "workflow-rollback-request.json"
            request_path.write_text(json.dumps({
                "schema_version": "1.0", "run_id": "vault-rollback-001",
                "job_root": str(manifest.parent.parent), "manifest_path": str(manifest),
                "policy_path": str(policy_path), "cache_mode": "off",
                "nodes": [
                    {"node_id": "plan", "command_kind": "review_vault_plan", "depends_on": [],
                     "request": vault_request("rollback-workflow-plan", False), "input_refs": []},
                    {"node_id": "apply", "command_kind": "review_vault_apply", "depends_on": ["plan"],
                     "request": vault_request("rollback-workflow-apply", True), "input_refs": []},
                    {"node_id": "rollback", "command_kind": "review_vault_rollback", "depends_on": ["apply"],
                     "request": vault_request("rollback-workflow-rollback", True),
                     "input_refs": [{"target_field": "/transaction_stage_manifest_path", "node_id": "apply",
                                     "output_name": "stage-manifest.json"}]},
                ],
            }, ensure_ascii=False), encoding="utf-8")

            planned_code, planned = self.invoke("plan", request_path)
            self.assertEqual((planned_code, planned["status"]), (0, "complete"), planned)
            run_code, ran = self.invoke("run", request_path)
            self.assertEqual(run_code, 0, ran)
            self.assertEqual(ran["status"], "complete", ran)
            self.assertEqual([node["status"] for node in ran["nodes"]], ["complete"] * 3, ran)
            run_nodes = {node["node_id"]: node for node in ran["nodes"]}
            submitted_paths = {node_id: dict(node["output_paths"]) for node_id, node in run_nodes.items()}
            submitted_bytes = {
                node_id: {name: Path(path).read_bytes() for name, path in paths.items()}
                for node_id, paths in submitted_paths.items()
            }
            submitted_attempts = {node_id: node["attempt"] for node_id, node in run_nodes.items()}
            for node in ran["nodes"]:
                self.assertIn("stage-manifest.json", node["output_paths"], node)
                self.assertEqual(node["attempt"], 1, node)

            apply_node = run_nodes["apply"]
            transaction_path = Path(apply_node["output_paths"]["transaction-manifest.json"])
            transaction = json.loads(transaction_path.read_text(encoding="utf-8"))
            self.assertEqual(transaction["state"], "committed")
            self.assertTrue(transaction["test_only"])
            same_files = [item for item in transaction["files"] if item["action"] == "same"]
            created_files = [item for item in transaction["files"] if item["action"] == "created"]
            self.assertTrue(same_files)
            self.assertTrue(created_files)
            self.assertEqual((review_root / same_files[0]["path"]).read_bytes(), preexisting_bytes)

            rollback_node = run_nodes["rollback"]
            self.assertIn("rollback-report.json", rollback_node["output_paths"])
            rollback_report = json.loads(Path(rollback_node["output_paths"]["rollback-report.json"])
                                         .read_text(encoding="utf-8"))
            self.assertEqual((rollback_report["status"], rollback_report["code"]),
                             ("complete", "rollback_complete"))
            self.assertEqual(rollback_report["transaction_id"], transaction["transaction_id"])
            outcomes = {item["path"]: item["action"] for item in rollback_report["files"]}
            for item in created_files:
                self.assertEqual(outcomes[item["path"]], "removed")
                self.assertFalse((review_root / item["path"]).exists())
            for item in transaction["files"]:
                if item["action"] != "created":
                    self.assertEqual(outcomes[item["path"]], "preserved_external")
                    retained = review_root / item["path"]
                    self.assertTrue(retained.is_file())
                    self.assertEqual(hashlib.sha256(retained.read_bytes()).hexdigest(), item["sha256"])
            self.assertEqual((review_root / same_files[0]["path"]).read_bytes(), preexisting_bytes)

            invocations_after_rollback = fake_log.read_bytes()
            status_code, status = self.invoke("status", request_path)
            self.assertEqual((status_code, status["status"]), (0, "complete"), status)
            resume_code, resumed = self.invoke("resume", request_path)
            self.assertEqual((resume_code, resumed["status"]), (0, "complete"), resumed)
            for response in (status, resumed):
                by_node = {node["node_id"]: node for node in response["nodes"]}
                self.assertEqual({node_id: node["output_paths"] for node_id, node in by_node.items()},
                                 submitted_paths)
                self.assertEqual({node_id: node["attempt"] for node_id, node in by_node.items()},
                                 submitted_attempts)
                self.assertEqual({node_id: {name: Path(path).read_bytes()
                                            for name, path in node["output_paths"].items()}
                                  for node_id, node in by_node.items()}, submitted_bytes)
            self.assertEqual(fake_log.read_bytes(), invocations_after_rollback)
