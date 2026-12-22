"""Public behavior of the shared translation task export/import CLI."""

from __future__ import annotations

import json
import hashlib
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
                "allow_controlled_test": True}), encoding="utf-8")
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
                "result_path": str(result_path), "attempt_id": "attempt-1", "allow_controlled_test": True}), encoding="utf-8")
            result_path.write_text(json.dumps({"schema_version": "1.0", "task_id": task["task_id"], "task_kind": "translation",
                "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
                "producer": {"execution_kind": "codex_task", "model": "gpt-6.1-luna", "effort": "medium", "task_ref": "codex-thread:sample"},
                "result": {"block_id": block_id, "translation": "sample translation"}, "evidence_refs": []}), encoding="utf-8")
            wrong_model = self.invoke(["import", "--request", str(import_request)], 3)
            self.assertEqual(json.loads(wrong_model.stdout)["code"], "producer_mismatch")
            result_path.write_text(json.dumps({"schema_version": "1.0", "task_id": task["task_id"], "task_kind": "translation",
                "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
                "producer": {"execution_kind": "codex_task", "model": "gpt-6.1-sol", "effort": "high", "task_ref": "codex-thread:sample"},
                "result": {"block_id": block_id, "translation": "sample translation"}, "evidence_refs": []}), encoding="utf-8")
            blocked = self.invoke(["import", "--request", str(import_request)], 2)
            self.assertEqual(json.loads(blocked.stdout)["code"], "waiting_model")
            self.assertFalse((manifest.parent / "workflow-stages" / "task-import-001").exists())

            result = {"block_id": block_id, "translation": "受控样例译文"}
            result_hash = hashlib.sha256((json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()
            raw = {"task_ref": "codex-agent:controlled-fixture", "turn_or_call_id": "fixture-call-001",
                "model": "gpt-6.1-sol", "effort": "high", "task_id": task["task_id"], "task_kind": "translation",
                "request_sha256": task["request_sha256"], "result_content_sha256": result_hash, "evidence_kind": "test_only"}
            raw_path = root / "controlled-record.json"
            raw_path.write_text(json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            trace = {"schema_version": "1.0", "capture_method": "codex_subagent_tool", "task_ref": raw["task_ref"],
                "turn_or_call_id": raw["turn_or_call_id"], "captured_at": "2026-10-23T00:00:00Z", "model": raw["model"],
                "effort": raw["effort"], "task_id": raw["task_id"], "task_kind": raw["task_kind"],
                "request_sha256": raw["request_sha256"], "result_content_sha256": result_hash, "evidence_kind": "test_only",
                "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
            trace_path = root / "controlled-trace.json"
            trace_path.write_text(json.dumps(trace, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            result_path.write_text(json.dumps({"schema_version": "1.0", "task_id": task["task_id"], "task_kind": "translation",
                "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
                "producer": {"execution_kind": "controlled_test", "model": "gpt-6.1-sol", "effort": "high", "task_ref": raw["task_ref"]},
                "result": result, "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
                    "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}, ensure_ascii=False), encoding="utf-8")
            imported = self.invoke(["import", "--request", str(import_request)], 0)
            self.assertEqual(json.loads(imported.stdout)["code"], "imported")
            import_dir = manifest.parent / "workflow-stages" / "task-import-001"
            for schema_name, filename in (("workflow_imported_result", "result.json"),
                ("workflow_import_report", "import-report.json"), ("workflow_translation_draft", "translation-draft.json"),
                ("workflow_stage_manifest", "stage-manifest.json")):
                schema = json.loads((ROOT / "schemas" / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
                jsonschema.validate(json.loads((import_dir / filename).read_text(encoding="utf-8")), schema)
            import sys
            sys.path.insert(0, str(ROOT / "scripts"))
            from workflow_task import load_translation_stage
            imported_stage = manifest.parent / "workflow-stages" / "task-import-001" / "stage-manifest.json"
            translation = load_translation_stage(imported_stage, allow_controlled_test=True)
            self.assertEqual(translation["translation"]["translation"], "受控样例译文")
            self.assertTrue(translation["test_only"])
            self.assertEqual(translation["translation"]["input_kind"], "synthetic")
            self.assertEqual(translation["translation"]["evidence_kind"], "test_only")
            self.assertFalse(translation["translation"]["human_reviewed"])
            repeated = self.invoke(["import", "--request", str(import_request)], 0)
            self.assertEqual(json.loads(repeated.stdout)["code"], "idempotent")
            registered = json.loads(manifest.read_text(encoding="utf-8"))
            source_path = Path(registered["source_pdf"])
            source_path.write_bytes(source_path.read_bytes() + b"stale-source")
            stale = self.invoke(["import", "--request", str(import_request)], 4)
            self.assertEqual(json.loads(stale.stdout)["code"], "source_hash_mismatch")

    def test_explicit_evaluation_export_preserves_pending_review_and_is_not_pass_eligible(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sys.path.insert(0, str(ROOT / "scripts"))
            from draft_articles import load_articles_stage
            from semantic_review import load_semantic_stage
            from workflow_contract import WorkflowError
            from workflow_task import load_translation_stage
            from tests.evaluation_fixtures import prepare_evaluation_articles

            paths = prepare_evaluation_articles(root, risk_tier="safety_critical")
            with self.assertRaises(WorkflowError) as translation_rejected:
                load_translation_stage(paths["translation_stage_manifest_path"], allow_controlled_test=True)
            self.assertEqual(translation_rejected.exception.code, "evaluation_only_rejected")
            with self.assertRaises(WorkflowError) as rejected:
                load_articles_stage(paths["articles_stage_manifest_path"], allow_controlled_test=True)
            self.assertEqual(rejected.exception.code, "evaluation_only_rejected")
            articles = load_articles_stage(paths["articles_stage_manifest_path"], allow_controlled_test=True,
                                           allow_evaluation_only=True)
            self.assertTrue(articles["evaluation_only"])
            self.assertEqual(articles["source_status"], "source_pending_review")
            self.assertFalse(articles["pass_eligible"])
            self.assertFalse(articles["human_reviewed"])
            self.assertEqual(articles["requirements_stage_manifest_path"], str(paths["requirements_stage_manifest_path"]))

            semantic = load_semantic_stage(paths["semantic_stage_manifest_path"], allow_controlled_test=True)
            self.assertTrue(semantic["evaluation_only"])
            self.assertEqual(semantic["source_status"], "source_pending_review")
            self.assertFalse(semantic["pass_eligible"])
            self.assertFalse(semantic["human_reviewed"])
            self.assertEqual(semantic["report"]["requirements_stage_manifest_path"], str(paths["requirements_stage_manifest_path"]))
            self.assertTrue(semantic["test_only"])

            task = json.loads(paths["semantic_task_stage_manifest_path"].parent.joinpath("task.json").read_text(encoding="utf-8"))
            self.assertTrue(task["evaluation_only"])
            self.assertEqual(task["source_status"], "source_pending_review")
            self.assertFalse(task["pass_eligible"])
            self.assertFalse(task["human_reviewed"])
            self.assertEqual(task["requirements_stage_manifest_path"], str(paths["requirements_stage_manifest_path"]))

            ordinary_article_request = root / "ordinary-articles.json"
            ordinary_article_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(paths["manifest"]),
                "stage_id": "ordinary-articles-on-evaluation", "candidate_stage_manifest_path": str(paths["candidate_stage_manifest_path"]),
                "source_advance_manifest_path": str(paths["source_advance_stage_manifest_path"]),
                "translation_stage_manifest_paths": [str(paths["translation_stage_manifest_path"])],
                "expected_block_ids": [paths["block"]["block_id"]], "allow_controlled_test": True}), encoding="utf-8")
            ordinary = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "draft_articles.py"),
                "build", "--request", str(ordinary_article_request)], cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", check=False, env={**os.environ, "PYTHONPATH": os.pathsep.join(
                    [str(ROOT / "scripts"), os.environ.get("PYTHONPATH", "")])})
            self.assertEqual(ordinary.returncode, 3, ordinary.stdout + ordinary.stderr)
            self.assertEqual(json.loads(ordinary.stdout)["code"], "evaluation_only_rejected")

        for risk_tier in ("ordinary", "unknown"):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                paths = prepare_evaluation_articles(root, risk_tier=risk_tier, build_downstream=False)
                request = root / "untyped-evaluation-export.json"
                request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(paths["manifest"]),
                    "stage_id": f"untyped-eval-{risk_tier}",
                    "source_advance_manifest_path": str(paths["source_advance_stage_manifest_path"]),
                    "candidate_stage_manifest_path": str(paths["candidate_stage_manifest_path"]),
                    "block_ids": [paths["block"]["block_id"]], "task_id": f"untyped-{risk_tier}",
                    "context_block_ids": [], "task_kind": "translation", "evaluation_only": True,
                    "requirements_stage_manifest_path": str(paths["requirements_stage_manifest_path"]),
                    "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "translator"},
                    "allow_controlled_test": True}), encoding="utf-8")
                rejected = self.invoke(["export", "--request", str(request)], 3)
                self.assertEqual(json.loads(rejected.stdout)["code"], "evaluation_risk_untyped")
                articles_request = root / "untyped-evaluation-articles.json"
                articles_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(paths["manifest"]),
                    "stage_id": f"untyped-eval-articles-{risk_tier}",
                    "candidate_stage_manifest_path": str(paths["candidate_stage_manifest_path"]),
                    "source_advance_manifest_path": str(paths["source_advance_stage_manifest_path"]),
                    "translation_stage_manifest_paths": [], "expected_block_ids": [paths["block"]["block_id"]],
                    "evaluation_only": True, "requirements_stage_manifest_path": str(paths["requirements_stage_manifest_path"]),
                    "allow_controlled_test": True}), encoding="utf-8")
                article_rejected = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "draft_articles.py"),
                    "build", "--request", str(articles_request)], cwd=ROOT, capture_output=True, text=True,
                    encoding="utf-8", check=False, env={**os.environ, "PYTHONPATH": os.pathsep.join(
                        [str(ROOT / "scripts"), os.environ.get("PYTHONPATH", "")])})
                self.assertEqual(article_rejected.returncode, 3, article_rejected.stdout + article_rejected.stderr)
                self.assertEqual(json.loads(article_rejected.stdout)["code"], "evaluation_risk_untyped")


if __name__ == "__main__":
    unittest.main()
