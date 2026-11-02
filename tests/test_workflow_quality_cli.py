"""Public workflow handoffs for controlled quality recovery tasks."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests import test_quality_control_cli as quality_tests
from tests import test_quality_recovery_cli as recovery_tests

ROOT = Path(__file__).resolve().parents[1]


class WorkflowQualityCliTests(unittest.TestCase):
    def invoke(self, command: str, path: Path) -> tuple[int, dict]:
        result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts/workflow.py"),
            command, "--request", str(path)], cwd=ROOT, capture_output=True,
            text=True, encoding="utf-8", check=False)
        try:
            return result.returncode, json.loads(result.stdout)
        except json.JSONDecodeError:
            self.fail(result.stdout + result.stderr)

    def test_quality_model_handoff_keeps_typed_waits_and_original_attempts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-workflow-quality-") as temporary:
            root = Path(temporary).resolve()
            manifest, record_request, _, _, _ = quality_tests.QualityControlCliTests().event_fixture(
                root, stage_kind="source", defect="unknown", population_count=2)
            recovery = recovery_tests.QualityRecoveryCliTests()
            recovery.invoke(["record", "--request", str(record_request)], 0)
            state = recovery.invoke(["status", "--request", str(root / "quality-status.json")], 0)
            registration = json.loads(manifest.read_text(encoding="utf-8"))
            common = {"schema_version": "1.0", "manifest_path": str(manifest), "stage_kind": "source",
                "pause_event_ids": state["pause_event_ids"],
                "revision_candidate_path": state["events"][0]["target_stage_manifest_path"],
                "allow_controlled_test": True}
            request_path = root / "quality-workflow.json"
            request_path.write_text(json.dumps({"schema_version": "1.0", "run_id": "quality-handoff-001",
                "job_root": str(manifest.parent.parent), "manifest_path": str(manifest),
                "policy_path": registration["policy_path"], "cache_mode": "read_write", "nodes": [
                    {"node_id": "export", "command_kind": "quality_recheck", "depends_on": [],
                     "request": {**common, "stage_id": "workflow-recheck-export", "model_task_id": "workflow-quality-task",
                         "expected_model_producer": {"model": "fixture-model", "effort": "medium", "role": "quality_reviewer"}},
                     "input_refs": []},
                    {"node_id": "import", "command_kind": "quality_recheck", "depends_on": ["export"],
                     "request": {**common, "stage_id": "workflow-recheck-import", "model_result_path": str(root / "model-result.json")},
                     "input_refs": [{"target_field": "/model_task_stage_manifest_path", "node_id": "export",
                                     "output_name": "stage-manifest.json"}]}]}), encoding="utf-8")
            code, planned = self.invoke("plan", request_path)
            self.assertEqual((code, planned["status"]), (0, "complete"), planned)
            code, waiting = self.invoke("run", request_path)
            self.assertEqual((code, waiting["status"]), (2, "waiting_model"), waiting)
            export = next(node for node in waiting["nodes"] if node["node_id"] == "export")
            self.assertEqual(export["status"], "waiting_model")
            self.assertEqual(export["attempt"], 1)
            self.assertEqual(export["cache_status"], "not_cacheable")
            self.assertIn("recheck-model-task.json", export["output_paths"])
            original_export = {name: Path(path).read_bytes() for name, path in export["output_paths"].items()}
            code, status = self.invoke("status", request_path)
            self.assertEqual((code, status["status"]), (2, "waiting_model"), status)
            self.assertEqual(status["nodes"][0]["output_paths"], export["output_paths"])
            task = json.loads(original_export["recheck-model-task.json"])
            recovery.model_result(root, task)
            code, imported = self.invoke("resume", request_path)
            self.assertEqual((code, imported["status"]), (2, "waiting_human"), imported)
            by_id = {node["node_id"]: node for node in imported["nodes"]}
            self.assertEqual(by_id["export"]["status"], "complete")
            self.assertEqual(by_id["import"]["status"], "waiting_human")
            self.assertEqual(by_id["import"]["cache_status"], "not_cacheable")
            report = json.loads(Path(by_id["import"]["output_paths"]["recheck-report.json"]).read_bytes())
            self.assertEqual(report["status"], "awaiting_human_review")
            self.assertIs(report["resolution_eligible"], True)
            self.assertIs(report["accepted_revision"]["test_only"], True)
            saved = {node_id: {name: Path(path).read_bytes() for name, path in node["output_paths"].items()}
                     for node_id, node in by_id.items()}
            self.assertEqual(saved["export"], original_export)
            for command in ("status", "resume"):
                code, again = self.invoke(command, request_path)
                self.assertEqual((code, again["status"]), (2, "waiting_human"), again)
                for node in again["nodes"]:
                    self.assertEqual(node["attempt"], 1)
                    self.assertEqual(node["output_paths"], by_id[node["node_id"]]["output_paths"])
                    self.assertEqual({name: Path(path).read_bytes() for name, path in node["output_paths"].items()},
                                     saved[node["node_id"]])
            self.assertIs(recovery.invoke(["status", "--request", str(root / "quality-status.json")], 0)["paused"], True)

    def test_quality_resume_waits_for_review_file_and_resolves_matching_phase_once(self) -> None:
        from job_contract import hash_file

        with tempfile.TemporaryDirectory(prefix="esa-workflow-quality-resume-") as temporary:
            root = Path(temporary).resolve()
            manifest, record_request, _, _, _ = quality_tests.QualityControlCliTests().event_fixture(
                root, stage_kind="source", defect="unknown", population_count=2)
            recovery = recovery_tests.QualityRecoveryCliTests()
            recovery.invoke(["record", "--request", str(record_request)], 0)
            state = recovery.invoke(["status", "--request", str(root / "quality-status.json")], 0)
            registration = json.loads(manifest.read_text(encoding="utf-8"))
            common = {"schema_version": "1.0", "manifest_path": str(manifest), "stage_kind": "source",
                "pause_event_ids": state["pause_event_ids"],
                "revision_candidate_path": state["events"][0]["target_stage_manifest_path"],
                "allow_controlled_test": True}
            phase_one = root / "quality-phase-one.json"
            phase_one.write_text(json.dumps({"schema_version": "1.0", "run_id": "quality-phase-one-001",
                "job_root": str(manifest.parent.parent), "manifest_path": str(manifest),
                "policy_path": registration["policy_path"], "cache_mode": "read_write", "nodes": [
                    {"node_id": "export", "command_kind": "quality_recheck", "depends_on": [],
                     "request": {**common, "stage_id": "workflow-resume-export-001",
                         "model_task_id": "workflow-resume-task-001",
                         "expected_model_producer": {"model": "fixture-model", "effort": "medium",
                             "role": "quality_reviewer"}}, "input_refs": []},
                    {"node_id": "import", "command_kind": "quality_recheck", "depends_on": ["export"],
                     "request": {**common, "stage_id": "workflow-resume-import-001",
                         "model_result_path": str(root / "model-result.json")},
                     "input_refs": [{"target_field": "/model_task_stage_manifest_path", "node_id": "export",
                         "output_name": "stage-manifest.json"}]}]}), encoding="utf-8")
            code, planned = self.invoke("plan", phase_one)
            self.assertEqual((code, planned["status"]), (0, "complete"), planned)
            code, waiting_model = self.invoke("run", phase_one)
            self.assertEqual((code, waiting_model["status"]), (2, "waiting_model"), waiting_model)
            export = next(node for node in waiting_model["nodes"] if node["node_id"] == "export")
            task = json.loads(Path(export["output_paths"]["recheck-model-task.json"]).read_bytes())
            recovery.model_result(root, task)
            code, waiting_human = self.invoke("resume", phase_one)
            self.assertEqual((code, waiting_human["status"]), (2, "waiting_human"), waiting_human)
            phase_nodes = {node["node_id"]: node for node in waiting_human["nodes"]}
            import_node = phase_nodes["import"]
            recheck_stage_path = Path(import_node["output_paths"]["stage-manifest.json"])
            report_path = recheck_stage_path.parent / "recheck-report.json"
            review_path = recheck_stage_path.parent / "required-human-review.json"
            report = json.loads(report_path.read_bytes())
            review = json.loads(review_path.read_bytes())
            original_phase = {node_id: {"attempt": node["attempt"], "paths": dict(node["output_paths"]),
                "bytes": {name: Path(path).read_bytes() for name, path in node["output_paths"].items()}}
                for node_id, node in phase_nodes.items()}
            self.assertEqual(import_node["attempt"], 1)

            reviewer_events_path = root / "reviewer-events.json"
            recovery_request = root / "quality-recovery-workflow.json"
            accepted = report["accepted_revision"]
            accepted_for_resume = {key: accepted[key] for key in
                ("kind", "manifest_path", "manifest_sha256", "candidates_sha256", "content_sha256")}
            recovery_request.write_text(json.dumps({"schema_version": "1.0", "run_id": "quality-resolution-001",
                "job_root": str(manifest.parent.parent), "manifest_path": str(manifest),
                "policy_path": registration["policy_path"], "cache_mode": "read_write", "nodes": [
                    {"node_id": "resolve", "command_kind": "quality_resume", "depends_on": [],
                     "request": {"schema_version": "1.0", "manifest_path": str(manifest),
                         "stage_kind": "source", "stage_id": "workflow-quality-resolution-001",
                         "recheck_stage_manifest_path": str(recheck_stage_path),
                         "pause_event_refs": report["pause_event_refs"], "accepted_revision": accepted_for_resume,
                         "reviewer_events_path": str(reviewer_events_path), "allow_controlled_test": True},
                     "input_refs": []}]}), encoding="utf-8")
            code, recovery_plan = self.invoke("plan", recovery_request)
            self.assertEqual((code, recovery_plan["status"]), (0, "complete"), recovery_plan)
            code, waiting_review_file = self.invoke("run", recovery_request)
            self.assertEqual((code, waiting_review_file["status"]), (2, "waiting_human"), waiting_review_file)
            review_node = waiting_review_file["nodes"][0]
            self.assertEqual(review_node["attempt"], 0, review_node)
            self.assertEqual(review_node["output_paths"], {}, review_node)
            self.assertFalse((manifest.parent / "control-events" / "workflow-quality-resolution-001").exists())

            evidence_path = root / "test-review-evidence.txt"
            evidence_path.write_text("Synthetic item-level review evidence.\n", encoding="utf-8")
            revision_hashes = {item["item_id"]: item["sha256"] for item in accepted["item_content_sha256"]}
            reviewer_events = [{"item_id": item_id, "review_categories": row["required_categories"],
                "verdict": "accepted", "reviewer": "synthetic-reviewer",
                "reviewed_at": "2026-10-23T00:02:00Z",
                "evidence": {"path": str(evidence_path), "sha256": hash_file(evidence_path)},
                "evidence_kind": "test_only", "revision_content_sha256": revision_hashes[item_id],
                "recheck_report_sha256": hash_file(report_path)}
                for item_id, row in ((item["item_id"], item)
                    for item in review["required_categories_by_item"])]
            reviewer_events_path.write_text(json.dumps(reviewer_events), encoding="utf-8")

            code, resolved = self.invoke("resume", recovery_request)
            self.assertEqual((code, resolved["status"]), (0, "complete"), resolved)
            resolution_node = resolved["nodes"][0]
            self.assertEqual((resolution_node["status"], resolution_node["attempt"]), ("complete", 1), resolution_node)
            event_paths = dict(resolution_node["output_paths"])
            event_bytes = {name: Path(path).read_bytes() for name, path in event_paths.items()}
            event = json.loads(Path(event_paths["event.json"]).read_bytes())
            self.assertEqual(event["event_kind"], "resolution")
            self.assertEqual(event["recheck_stage_manifest_path"], str(recheck_stage_path))
            self.assertEqual(event["reviewer_events"], reviewer_events)
            self.assertEqual(len([path for path in (manifest.parent / "control-events").glob("*/event.json")
                                  if json.loads(path.read_bytes()).get("event_kind") == "resolution"]), 1)

            for command in ("status", "resume"):
                code, again = self.invoke(command, recovery_request)
                self.assertEqual((code, again["status"]), (0, "complete"), again)
                current_node = again["nodes"][0]
                self.assertEqual((current_node["attempt"], current_node["output_paths"]), (1, event_paths))
                self.assertEqual({name: Path(path).read_bytes() for name, path in current_node["output_paths"].items()},
                    event_bytes)
                self.assertEqual(len([path for path in (manifest.parent / "control-events").glob("*/event.json")
                                      if json.loads(path.read_bytes()).get("event_kind") == "resolution"]), 1)

            for command in ("status", "resume"):
                code, phase = self.invoke(command, phase_one)
                self.assertEqual((code, phase["status"]), (0, "complete"), phase)
                for node in phase["nodes"]:
                    original = original_phase[node["node_id"]]
                    self.assertEqual(node["attempt"], original["attempt"])
                    self.assertEqual(node["output_paths"], original["paths"])
                    self.assertEqual({name: Path(path).read_bytes() for name, path in node["output_paths"].items()},
                        original["bytes"])

            reviewer_events_path.write_bytes(reviewer_events_path.read_bytes() + b"\n")
            for command in ("status", "resume"):
                code, stale = self.invoke(command, recovery_request)
                self.assertEqual((code, stale["status"]), (4, "stale"), stale)
                stale_node = stale["nodes"][0]
                self.assertEqual((stale_node["attempt"], stale_node["output_paths"]), (1, event_paths))
                self.assertEqual({name: Path(path).read_bytes() for name, path in event_paths.items()}, event_bytes)
                self.assertEqual(len([path for path in (manifest.parent / "control-events").glob("*/event.json")
                                      if json.loads(path.read_bytes()).get("event_kind") == "resolution"]), 1)
