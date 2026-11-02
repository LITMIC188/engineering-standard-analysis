"""Public workflow behavior while requirements and semantic exports await results."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from tests import test_draft_articles_cli as draft_articles_fixture
from tests.workflow_full_driver import node, ref

ROOT = Path(__file__).resolve().parents[1]


class WorkflowModelWaitCliTests(unittest.TestCase):
    def temporary_root(self) -> Path:
        from tests.test_workflow_cli import WorkflowCliTests

        helper = WorkflowCliTests()
        root = helper.temporary_root()
        self.addCleanup(helper.doCleanups)
        return root

    def invoke(self, command: str, request: Path, expected: int) -> dict:
        from tests.test_workflow_cli import WorkflowCliTests

        return WorkflowCliTests().invoke(command, request, expected)

    def assert_export_waits_before_import(self, kind: str) -> None:
        root = self.temporary_root()
        articles_cli = draft_articles_fixture.DraftArticlesCliTests()
        manifest, candidate_stage, advance_stage, candidate = articles_cli.prepare(root)
        ids = [block["block_id"] for block in candidate["blocks"]]
        articles_stage = None
        if kind == "semantic":
            articles_request = articles_cli.request(root, manifest, candidate_stage,
                advance_stage, ids)
            articles_cli.invoke(articles_request, 0)
            articles_stage = manifest.parent / "workflow-stages" / "articles-001" / "stage-manifest.json"

        expected_producer = {"model": "fixture-model", "effort": "medium",
                             "role": "extractor" if kind == "requirements" else "reviewer"}
        export_request = {"schema_version": "1.0", "manifest_path": str(manifest),
            "stage_id": f"wait-{kind}-export", "task_id": f"wait-{kind}-task",
            "block_ids": ids, "expected_producer": expected_producer, "allow_controlled_test": True}
        if kind == "requirements":
            export_request.update(source_advance_manifest_path=str(advance_stage),
                candidate_stage_manifest_path=str(candidate_stage), task_kind="requirements", source_mode="ready")
            export_kind, import_kind = "requirements_export", "requirements_import"
        else:
            export_request.update(articles_stage_manifest_path=str(articles_stage), context_block_ids=[])
            export_kind, import_kind = "semantic_export", "semantic_import"

        result_path = root / f"{kind}-result.json"
        import_request = {"schema_version": "1.0", "manifest_path": str(manifest),
            "stage_id": f"wait-{kind}-import", "task_stage_manifest_path": str(candidate_stage),
            "result_path": str(result_path), "attempt_id": f"wait-{kind}-attempt",
            "allow_controlled_test": True}
        request_path = root / f"wait-{kind}-workflow.json"
        request_path.write_text(json.dumps({"schema_version": "1.0", "run_id": f"wait-{kind}",
            "job_root": str(root / "jobs"), "policy_path": str(root / "policy.json"),
            "manifest_path": str(manifest), "cache_mode": "off", "nodes": [
                node("export", export_kind, export_request),
                node("import", import_kind, import_request, depends=("export",),
                     refs=(ref("task_stage_manifest_path", "export"),)),
            ]}), encoding="utf-8")

        self.invoke("plan", request_path, 0)
        waiting = self.invoke("run", request_path, 2)
        self.assertEqual(waiting["status"], "waiting_model", waiting)
        export_node, import_node = waiting["nodes"]
        self.assertEqual((export_node["status"], export_node["attempt"]), ("waiting_model", 1))
        self.assertEqual((import_node["status"], import_node["attempt"]), ("pending", 0))
        import_dir = manifest.parent / "workflow-stages" / f"wait-{kind}-import"
        self.assertFalse(import_dir.exists())

        export_paths = dict(export_node["output_paths"])
        export_bytes = {name: Path(path).read_bytes() for name, path in export_paths.items()}
        for command in ("status", "resume"):
            current = self.invoke(command, request_path, 2)
            self.assertEqual(current["status"], "waiting_model", current)
            current_export, current_import = current["nodes"]
            self.assertEqual((current_export["status"], current_export["attempt"]), ("waiting_model", 1))
            self.assertEqual(current_export["output_paths"], export_paths)
            self.assertEqual((current_import["status"], current_import["attempt"]), ("pending", 0))
            self.assertEqual({name: Path(path).read_bytes() for name, path in export_paths.items()}, export_bytes)
            self.assertFalse(import_dir.exists())

    def test_requirements_export_waits_before_import_when_result_is_missing(self) -> None:
        self.assert_export_waits_before_import("requirements")

    def test_semantic_export_waits_before_import_when_result_is_missing(self) -> None:
        self.assert_export_waits_before_import("semantic")


if __name__ == "__main__":
    unittest.main()
