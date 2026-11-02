"""Public workflow adapter for test-only review-impact evidence reuse."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.review_impact_fixtures import create_accepted_two_item_comparison, write_compare_request

ROOT = Path(__file__).resolve().parents[1]


class WorkflowImpactCliTests(unittest.TestCase):
    def invoke(self, command: str, request_path: Path) -> tuple[int, dict]:
        result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts/workflow.py"),
            command, "--request", str(request_path)], cwd=ROOT, capture_output=True,
            text=True, encoding="utf-8", check=False)
        try:
            return result.returncode, json.loads(result.stdout)
        except json.JSONDecodeError:
            self.fail(result.stdout + result.stderr)

    def test_workflow_compares_changed_items_without_new_review_or_ledger_event(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-workflow-impact-") as temporary:
            root = Path(temporary).resolve()
            paths = create_accepted_two_item_comparison(root)
            manifest = paths["manifest"]
            compare = json.loads(write_compare_request(paths, stage_id="workflow-impact").read_text(encoding="utf-8"))
            registration = json.loads(manifest.read_text(encoding="utf-8"))
            ledger_bytes = paths["old_ledger"].read_bytes()
            request_path = root / "impact-workflow.json"
            request_path.write_text(json.dumps({"schema_version": "1.0", "run_id": "impact-workflow-001",
                "job_root": str(manifest.parent.parent), "manifest_path": str(manifest),
                "policy_path": registration["policy_path"], "cache_mode": "read_write", "nodes": [
                    {"node_id": "compare", "command_kind": "review_impact_compare", "depends_on": [],
                     "request": compare, "input_refs": []}]}), encoding="utf-8")
            code, planned = self.invoke("plan", request_path)
            self.assertEqual((code, planned["status"]), (0, "complete"), planned)
            code, ran = self.invoke("run", request_path)
            self.assertEqual((code, ran["status"]), (0, "complete"), ran)
            node = ran["nodes"][0]
            self.assertEqual((node["status"], node["attempt"], node["cache_status"]),
                             ("complete", 1, "not_cacheable"))
            output_paths = node["output_paths"]
            self.assertEqual(set(output_paths), {"impact-report.json", "inherited-evidence.json",
                                                "review-queue.json", "stage-manifest.json"})
            original_bytes = {name: Path(path).read_bytes() for name, path in output_paths.items()}
            inherited = json.loads(original_bytes["inherited-evidence.json"])
            queue = json.loads(original_bytes["review-queue.json"])
            report = json.loads(original_bytes["impact-report.json"])
            old_items = {item["item_id"]: item for item in paths["old_package"]["items"]}
            new_items = {item["item_id"]: item for item in paths["new_package"]["items"]}
            changed = [item_id for item_id in old_items
                       if old_items[item_id]["content_sha256"] != new_items[item_id]["content_sha256"]]
            self.assertEqual(queue["pending_item_ids"], changed)
            self.assertEqual(len(inherited["items"]), 1)
            original = paths["old_submission"]
            for inherited_key, original_key in (("original_reviewer_id", "reviewer_id"),
                    ("original_submitted_at", "submitted_at"), ("original_submission_id", "submission_id"),
                    ("original_scope_items", "scope_items"), ("approval_evidence", "approval_evidence")):
                self.assertEqual(inherited["items"][0][inherited_key], original[original_key])
            self.assertIs(report["test_only"], True)
            self.assertEqual(paths["old_ledger"].read_bytes(), ledger_bytes)
            self.assertFalse((Path(output_paths["stage-manifest.json"]).parent / "submission.json").exists())
            for command in ("status", "resume"):
                code, current = self.invoke(command, request_path)
                self.assertEqual((code, current["status"]), (0, "complete"), current)
                current_node = current["nodes"][0]
                self.assertEqual(current_node["output_paths"], output_paths)
                self.assertEqual(current_node["attempt"], 1)
                self.assertEqual({name: Path(path).read_bytes() for name, path in output_paths.items()}, original_bytes)
                self.assertEqual(paths["old_ledger"].read_bytes(), ledger_bytes)
