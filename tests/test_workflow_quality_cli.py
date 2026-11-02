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
