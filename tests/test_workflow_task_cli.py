"""Public behavior of the shared translation task export/import CLI."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "workflow_task.py"


class WorkflowTaskCliTests(unittest.TestCase):
    def invoke(self, args: list[str], expected: int) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
        result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), *args], cwd=ROOT,
                                capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        evidence_dir = os.environ.get("ESA_TEST_EVIDENCE_DIR")
        if evidence_dir:
            with (Path(evidence_dir) / "cli-observations.log").open("a", encoding="utf-8") as stream:
                stream.write(f"COMMAND: python -X utf8 scripts/workflow_task.py {' '.join(args)}\n")
                stream.write(f"EXIT: {result.returncode}\nSTDOUT:\n{result.stdout}STDERR:\n{result.stderr}\n")
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_help_exposes_only_translation_export_and_import(self) -> None:
        result = self.invoke(["--help"], 0)
        self.assertIn("export", result.stdout)
        self.assertIn("import", result.stdout)
        self.assertNotIn("semantic_review", result.stdout)
        self.assertNotIn("requirements", result.stdout)

    def test_invalid_export_request_is_rejected_without_creating_a_stage(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            request = root / "request.json"
            request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(root / "absent"),
                "stage_id": "task-1", "source_advance_manifest_path": str(root / "advance.json"),
                "candidate_stage_manifest_path": str(root / "candidate.json"), "block_ids": [],
                "task_id": "task-1", "context_block_ids": [], "task_kind": "translation",
                "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "translator"},
                "allow_controlled_test": False}), encoding="utf-8")
            result = self.invoke(["export", "--request", str(request)], 3)
            self.assertEqual(json.loads(result.stdout)["status"], "rejected")
            self.assertFalse((root / "workflow-stages").exists())

    def test_ready_block_exports_and_untraced_model_result_stays_waiting(self) -> None:
        from tests.test_source_advance_cli import SourceAdvanceCliTests

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = SourceAdvanceCliTests()
            manifest, candidate_manifest, review_manifest, candidate = fixture.prepare_pipeline(root)
            advance_stage, advance_response = fixture.advance(root, manifest, candidate_manifest, review_manifest)
            self.assertEqual(advance_response["status"], "complete")
            block_id = candidate["blocks"][0]["block_id"]
            request = root / "workflow-export.json"
            request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "task-export-001", "source_advance_manifest_path": str(advance_stage / "stage-manifest.json"),
                "candidate_stage_manifest_path": str(candidate_manifest), "block_ids": [block_id], "task_id": "translation-001",
                "context_block_ids": [], "task_kind": "translation",
                "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "translator"},
                "allow_controlled_test": False}), encoding="utf-8")
            exported = self.invoke(["export", "--request", str(request)], 0)
            self.assertEqual(json.loads(exported.stdout)["status"], "complete")
            task_dir = manifest.parent / "workflow-stages" / "task-export-001"
            task = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
            self.assertEqual(task["block_ids"], [block_id])
            self.assertEqual(json.loads((task_dir / "task-status.json").read_text(encoding="utf-8"))["status"], "waiting_model")
            try:
                import jsonschema
            except ImportError:
                self.skipTest("jsonschema is unavailable for this optional schema check")
            for name, artifact in (("workflow_task", task), ("workflow_stage_manifest", json.loads((task_dir / "stage-manifest.json").read_text(encoding="utf-8")))):
                schema = json.loads((ROOT / "schemas" / f"{name}.schema.json").read_text(encoding="utf-8"))
                jsonschema.validate(artifact, schema)

            result_path = root / "untraced-result.json"
            result_path.write_text(json.dumps({"schema_version": "1.0", "task_id": task["task_id"], "task_kind": "translation",
                "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
                "producer": {"execution_kind": "codex_task", "model": "gpt-6.1-sol", "effort": "high", "task_ref": "codex-thread:sample"},
                "result": {"block_id": block_id, "translation": "sample translation"}, "evidence_refs": []}), encoding="utf-8")
            import_request = root / "workflow-import.json"
            import_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "task-import-001", "task_stage_manifest_path": str(task_dir / "stage-manifest.json"),
                "result_path": str(result_path), "attempt_id": "attempt-1", "allow_controlled_test": False}), encoding="utf-8")
            blocked = self.invoke(["import", "--request", str(import_request)], 2)
            self.assertEqual(json.loads(blocked.stdout)["code"], "waiting_model")
            self.assertFalse((manifest.parent / "workflow-stages" / "task-import-001").exists())


if __name__ == "__main__":
    unittest.main()
