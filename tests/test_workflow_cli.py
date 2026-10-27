"""Public workflow CLI behavior for bootstrap and recovery."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import shutil
import unittest
from uuid import uuid4

from tests.test_job_preflight_cli import one_page_pdf


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "workflow.py"


class WorkflowCliTests(unittest.TestCase):
    def temporary_root(self) -> Path:
        root = ROOT / f".workflow-cli-{uuid4().hex}"
        root.mkdir()
        self.addCleanup(shutil.rmtree, root)
        return root

    def invoke(self, command: str, request: Path, expected: int) -> dict:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(CLI), command, "--request", str(request)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def make_request(self, root: Path, *, command_kind: str = "register_pdf") -> tuple[Path, Path]:
        inputs = root / "inputs"
        inputs.mkdir()
        source = inputs / "synthetic.pdf"
        source.write_bytes(one_page_pdf())
        jobs = root / "jobs"
        jobs.mkdir()
        policy = root / "policy.json"
        policy.write_text(json.dumps({
            "schema_version": "1.0",
            "job_roots": [str(jobs)],
            "review_vault_roots": [],
            "production_roots": [str(root / "production")],
        }), encoding="utf-8")
        request = {
            "schema_version": "1.0",
            "run_id": "resume-001",
            "job_root": str(jobs),
            "policy_path": str(policy),
            "cache_mode": "off",
            "nodes": [{
                "node_id": "register",
                "command_kind": command_kind,
                "depends_on": [],
                "request": {
                    "schema_version": "1.0",
                    "job_id": "SYNTH-001",
                    "standard_id": "SYNTHETIC-STD",
                    "edition": "2026-test",
                    "source_pdf": str(source),
                    "job_root": str(jobs),
                    "policy_path": str(policy),
                },
                "input_refs": [],
            }],
        }
        request_path = root / "workflow-request.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        return request_path, source

    def test_workflow_bootstraps_a_job_from_an_unregistered_read_only_pdf(self) -> None:
        root = self.temporary_root()
        request_path, source = self.make_request(root)
        source_hash = hashlib.sha256(source.read_bytes()).hexdigest()

        planned = self.invoke("plan", request_path, 0)
        self.assertEqual(planned["status"], "complete")
        ran = self.invoke("run", request_path, 0)

        manifest_path = root / "jobs" / "SYNTH-001" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(ran["status"], "complete")
        self.assertEqual(manifest["status"], "ready")
        self.assertEqual(manifest["source_sha256"], source_hash)
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), source_hash)
        run_dir = root / "jobs" / "workflow-runs" / "resume-001"
        self.assertTrue((run_dir / "plan.json").is_file())
        self.assertTrue((run_dir / "run-manifest.json").is_file())

        before = (run_dir / "run-manifest.json").read_bytes()
        resumed = self.invoke("resume", request_path, 0)
        after = (run_dir / "run-manifest.json").read_bytes()
        self.assertEqual(resumed["status"], "complete")
        self.assertEqual(before, after)

    def test_workflow_rejects_unknown_command_kinds_before_creating_run_state(self) -> None:
        root = self.temporary_root()
        request_path, _ = self.make_request(root, command_kind="shell")

        result = self.invoke("plan", request_path, 3)

        self.assertEqual(result["status"], "rejected")
        self.assertFalse((root / "jobs" / "workflow-runs" / "resume-001").exists())

    def test_resume_revalidates_source_stage_outputs_before_reusing_completion(self) -> None:
        root = self.temporary_root()
        request_path, source = self.make_request(root)
        from tests.test_source_text_cli import text_pdf
        source.write_bytes(text_pdf(root / "generated.pdf"))
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["nodes"].append({
            "node_id": "extract",
            "command_kind": "source_text",
            "depends_on": ["register"],
            "request": {"schema_version": "1.0", "stage_id": "text-001", "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}],
        })
        request_path.write_text(json.dumps(request), encoding="utf-8")

        self.invoke("plan", request_path, 0)
        self.invoke("run", request_path, 0)
        stage = root / "jobs" / "SYNTH-001" / "source-stages" / "text-001"
        candidate_path = stage / "candidates.json"
        candidate_path.write_bytes(candidate_path.read_bytes() + b" ")

        response = self.invoke("resume", request_path, 4)

        self.assertEqual(response["status"], "stale")
        self.assertEqual(response["nodes"][-1]["status"], "stale")

    def test_model_wait_is_persisted_and_import_runs_only_after_result_arrives(self) -> None:
        from tests.test_source_advance_cli import SourceAdvanceCliTests

        root = self.temporary_root()
        fixture = SourceAdvanceCliTests()
        manifest, candidate_manifest, review_manifest, candidate = fixture.prepare_pipeline(root)
        advance_stage, _ = fixture.advance(root, manifest, candidate_manifest, review_manifest)
        jobs = root / "jobs"
        result_path = root / "model-result.json"
        request_path = root / "workflow-request.json"
        block_id = candidate["blocks"][0]["block_id"]
        request = {
            "schema_version": "1.0", "run_id": "model-wait", "job_root": str(jobs),
            "policy_path": str(root / "policy.json"), "manifest_path": str(manifest), "cache_mode": "off",
            "nodes": [
                {"node_id": "export", "command_kind": "translation_export", "depends_on": [],
                 "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "workflow-export", "source_advance_manifest_path": str(advance_stage / "stage-manifest.json"),
                             "candidate_stage_manifest_path": str(candidate_manifest), "block_ids": [block_id], "task_id": "model-wait-task",
                             "context_block_ids": [], "task_kind": "translation", "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "translator"},
                             "allow_controlled_test": True}, "input_refs": []},
                {"node_id": "import", "command_kind": "translation_import", "depends_on": ["export"],
                 "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "workflow-import", "result_path": str(result_path),
                             "attempt_id": "attempt-1", "allow_controlled_test": True},
                 "input_refs": [{"target_field": "/task_stage_manifest_path", "node_id": "export", "output_name": "stage-manifest.json"}]},
            ],
        }
        request_path.write_text(json.dumps(request), encoding="utf-8")
        self.invoke("plan", request_path, 0)

        waiting = self.invoke("run", request_path, 2)
        self.assertEqual(waiting["status"], "waiting_model")
        self.assertFalse((manifest.parent / "workflow-stages" / "workflow-import").exists())

        task_dir = manifest.parent / "workflow-stages" / "workflow-export"
        task = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
        result = {"block_id": block_id, "translation": "受控工作流译文"}
        result_hash = hashlib.sha256((json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()
        raw = {"task_ref": "codex-agent:workflow-fixture", "turn_or_call_id": "workflow-call-001", "model": "gpt-6.1-sol", "effort": "high",
               "task_id": task["task_id"], "task_kind": "translation", "request_sha256": task["request_sha256"],
               "result_content_sha256": result_hash, "evidence_kind": "test_only"}
        raw_path = root / "controlled-record.json"
        raw_path.write_text(json.dumps(raw, sort_keys=True), encoding="utf-8")
        trace = {"schema_version": "1.0", "capture_method": "codex_subagent_tool", "task_ref": raw["task_ref"],
                 "turn_or_call_id": raw["turn_or_call_id"], "captured_at": "2026-10-23T00:00:00Z", "model": raw["model"],
                 "effort": raw["effort"], "task_id": raw["task_id"], "task_kind": raw["task_kind"],
                 "request_sha256": raw["request_sha256"], "result_content_sha256": result_hash, "evidence_kind": "test_only",
                 "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
        trace_path = root / "controlled-trace.json"
        trace_path.write_text(json.dumps(trace, sort_keys=True), encoding="utf-8")
        result_path.write_text(json.dumps({"schema_version": "1.0", "task_id": task["task_id"], "task_kind": "translation",
             "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
             "producer": {"execution_kind": "controlled_test", "model": "gpt-6.1-sol", "effort": "high", "task_ref": raw["task_ref"]},
             "result": result, "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
                 "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}), encoding="utf-8")

        completed = self.invoke("resume", request_path, 0)
        self.assertEqual(completed["status"], "complete")
        self.assertEqual(completed["nodes"][-1]["status"], "complete")
        self.invoke("resume", request_path, 0)
        self.assertEqual(len(list((manifest.parent / "workflow-stages").glob("workflow-import-r*/stage-manifest.json"))), 0)

    def test_resigned_source_advance_output_is_recomputed_before_workflow_reuse(self) -> None:
        from tests.test_source_advance_cli import SourceAdvanceCliTests

        root = self.temporary_root()
        manifest, candidate_manifest, review_manifest, _ = SourceAdvanceCliTests().prepare_pipeline(root)
        request_path = root / "workflow-request.json"
        request = {"schema_version": "1.0", "run_id": "advance-integrity", "job_root": str(root / "jobs"),
            "policy_path": str(root / "policy.json"), "manifest_path": str(manifest), "cache_mode": "off",
            "nodes": [{"node_id": "advance", "command_kind": "source_advance", "depends_on": [],
                "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "workflow-advance",
                    "candidate_stage_manifest_path": str(candidate_manifest), "review_stage_manifest_path": str(review_manifest),
                    "allow_controlled_test": True}, "input_refs": []}]}
        request_path.write_text(json.dumps(request), encoding="utf-8")
        self.invoke("plan", request_path, 0)
        self.invoke("run", request_path, 0)

        stage_dir = manifest.parent / "source-stages" / "workflow-advance"
        output_path = stage_dir / "machine-snapshot.json"
        output = json.loads(output_path.read_text(encoding="utf-8"))
        output["releasable_block_ids"] = ["B-ffffffffffffffffffff"]
        output_path.write_text(json.dumps(output, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        stage_manifest_path = stage_dir / "stage-manifest.json"
        stage_record = json.loads(stage_manifest_path.read_text(encoding="utf-8"))
        for item in stage_record["outputs"]:
            item_path = stage_dir / item["path"]
            item["sha256"] = hashlib.sha256(item_path.read_bytes()).hexdigest()
        unsigned = {key: value for key, value in stage_record.items() if key != "manifest_sha256"}
        stage_record["manifest_sha256"] = hashlib.sha256((json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()
        stage_manifest_path.write_text(json.dumps(stage_record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")

        response = self.invoke("resume", request_path, 4)
        self.assertEqual(response["status"], "stale")
        self.assertEqual(response["nodes"][0]["status"], "stale")

    def test_array_input_refs_survive_plan_run_and_resume_without_mutating_request(self) -> None:
        from tests.workflow_fixtures import text_pdf_pages

        root = self.temporary_root()
        request_path, source = self.make_request(root)
        source.write_bytes(text_pdf_pages([["1 Scope", "This synthetic clause is traceable."]]))
        request = json.loads(request_path.read_text(encoding="utf-8"))
        register_ref = [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]
        request["nodes"].extend([
            {"node_id": "extract-a", "command_kind": "source_text", "depends_on": ["register"],
             "request": {"schema_version": "1.0", "stage_id": "extract-a", "source_lang": "en", "input_kind": "synthetic"},
             "input_refs": list(register_ref)},
            {"node_id": "extract-b", "command_kind": "source_text", "depends_on": ["register"],
             "request": {"schema_version": "1.0", "stage_id": "extract-b", "source_lang": "en", "input_kind": "synthetic"},
             "input_refs": list(register_ref)},
            {"node_id": "bundle", "command_kind": "audit_bundle_render", "depends_on": ["extract-a", "extract-b"],
             "request": {"schema_version": "1.0", "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"), "stage_id": "array-bundle", "articles_stage_manifest_path": str(root / "unused-articles.json"),
                         "requirements_stage_manifest_paths": [], "sampling_stage_manifest_path": str(root / "unused-sampling.json"),
                         "allow_controlled_test": True},
             "input_refs": [
                 {"target_field": "/requirements_stage_manifest_paths", "node_id": "extract-a", "output_name": "stage-manifest.json"},
                 {"target_field": "/requirements_stage_manifest_paths", "node_id": "extract-b", "output_name": "stage-manifest.json"},
             ]},
        ])
        request_path.write_text(json.dumps(request), encoding="utf-8")
        original = request_path.read_bytes()

        self.invoke("plan", request_path, 0)
        self.assertEqual(request_path.read_bytes(), original)
        run = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "run", "--request", str(request_path), "--through", "extract-b"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(request_path.read_bytes(), original)
        self.invoke("resume", request_path, 3)
        run_manifest = json.loads((root / "jobs" / "workflow-runs" / "resume-001" / "run-manifest.json").read_text(encoding="utf-8"))
        bound_path = Path(next(item for item in run_manifest["nodes"] if item["node_id"] == "bundle")["request_path"])
        bound = json.loads(bound_path.read_text(encoding="utf-8"))
        self.assertEqual(bound["requirements_stage_manifest_paths"], [
            str(root / "jobs" / "SYNTH-001" / "source-stages" / "extract-a" / "stage-manifest.json"),
            str(root / "jobs" / "SYNTH-001" / "source-stages" / "extract-b" / "stage-manifest.json"),
        ])
        self.assertEqual(request_path.read_bytes(), original)

    def test_waiting_translation_export_becomes_stale_after_quality_pause(self) -> None:
        from tests.test_quality_control_cli import QualityControlCliTests
        from tests.test_source_advance_cli import SourceAdvanceCliTests

        root = self.temporary_root()
        quality_fixture = QualityControlCliTests()
        manifest, record_request, _, event, _ = quality_fixture.event_fixture(root)
        candidate = Path(event["target_stage_manifest_path"])
        review = manifest.parent / "source-stages" / "review-sampling" / "stage-manifest.json"
        candidate_data = json.loads((candidate.parent / "candidates.json").read_text(encoding="utf-8"))
        advance_request = root / "workflow-advance-request.json"
        advance_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
            "stage_id": "workflow-advance", "candidate_stage_manifest_path": str(candidate),
            "review_stage_manifest_path": str(review), "allow_controlled_test": True}), encoding="utf-8")
        advance = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "source_advance.py"),
            "advance", "--request", str(advance_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(advance.returncode, 0, advance.stdout + advance.stderr)
        block_id = candidate_data["blocks"][0]["block_id"]
        request_path = root / "workflow-request.json"
        request = {"schema_version": "1.0", "run_id": "quality-pause", "job_root": str(root / "jobs"),
            "policy_path": str(root / "policy.json"), "manifest_path": str(manifest), "cache_mode": "off",
            "nodes": [{"node_id": "export", "command_kind": "translation_export", "depends_on": [],
                "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "workflow-task-export",
                    "source_advance_manifest_path": str(manifest.parent / "source-stages" / "workflow-advance" / "stage-manifest.json"),
                    "candidate_stage_manifest_path": str(candidate), "block_ids": [block_id], "task_id": "quality-pause-task",
                    "context_block_ids": [], "task_kind": "translation", "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "translator"},
                    "allow_controlled_test": True}, "input_refs": []}]}
        request_path.write_text(json.dumps(request), encoding="utf-8")
        self.invoke("plan", request_path, 0)
        self.invoke("run", request_path, 2)
        quality_fixture.invoke(ROOT / "scripts" / "quality_control.py", ["record", "--request", str(record_request)], 0)

        status = self.invoke("status", request_path, 4)
        self.assertEqual(status["status"], "stale")
        resumed = self.invoke("resume", request_path, 4)
        self.assertEqual(resumed["status"], "stale")

    def test_activity_record_uses_the_fixed_public_cli_once(self) -> None:
        root = self.temporary_root()
        request_path, _ = self.make_request(root)
        request = json.loads(request_path.read_text(encoding="utf-8"))
        event_path = root / "activity-event.json"
        event_path.write_text(json.dumps({"schema_version": "1.0", "event_id": "event-001", "job_id": "SYNTH-001",
            "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "fixture-1", "stage": "review",
            "run_id": "run-001", "cold_run": True, "scope_id": "full", "delivery_endpoint": "draft", "actor_id": "fixture-reviewer",
            "category": "review", "start": "2026-10-21T09:00:00+08:00", "end": "2026-10-21T09:30:00+08:00",
            "operation_count": 1, "evidence_kind": "test_only"}), encoding="utf-8")
        request["nodes"].append({"node_id": "activity", "command_kind": "activity_record", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"), "event_path": str(event_path)},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]})
        request_path.write_text(json.dumps(request), encoding="utf-8")

        self.invoke("plan", request_path, 0)
        completed = self.invoke("run", request_path, 0)
        activity_log = root / "jobs" / "SYNTH-001" / "activities.jsonl"
        self.assertEqual(len(activity_log.read_text(encoding="utf-8").splitlines()), 1)
        self.invoke("status", request_path, 0)
        self.invoke("resume", request_path, 0)
        self.assertEqual(len(activity_log.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(completed["status"], "complete")

    def test_quality_status_adapter_revalidates_its_saved_snapshot(self) -> None:
        root = self.temporary_root()
        request_path, _ = self.make_request(root)
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["nodes"].append({"node_id": "quality", "command_kind": "quality_status", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"), "stage_kind": "source"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]})
        request_path.write_text(json.dumps(request), encoding="utf-8")

        self.invoke("plan", request_path, 0)
        result = self.invoke("run", request_path, 0)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.invoke("status", request_path, 0)["status"], "complete")
        self.assertEqual(self.invoke("resume", request_path, 0)["status"], "complete")

    def test_plan_rejects_explicit_cross_job_manifest_binding(self) -> None:
        root = self.temporary_root()
        request_path, _ = self.make_request(root)
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["nodes"].append({"node_id": "extract", "command_kind": "source_text", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "manifest_path": str(root / "jobs" / "OTHER" / "manifest.json"),
                        "stage_id": "cross-job-text", "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": []})
        request_path.write_text(json.dumps(request), encoding="utf-8")

        response = self.invoke("plan", request_path, 3)

        self.assertEqual(response["code"], "manifest_path_mismatch")
        self.assertFalse((root / "jobs" / "workflow-runs" / "resume-001").exists())

    def test_resume_retries_interrupted_stage_with_new_identity_and_actual_path(self) -> None:
        from tests.workflow_fixtures import text_pdf_pages

        root = self.temporary_root()
        request_path, source = self.make_request(root)
        source.write_bytes(text_pdf_pages([["1 Scope", "A synthetic clause is traceable."]]))
        request = json.loads(request_path.read_text(encoding="utf-8"))
        from tests.test_source_review_cli import SourceReviewCliTests
        review_fixture = SourceReviewCliTests()
        expected_text_request = root / "expected-text-request.json"
        expected_text_request.write_text(json.dumps({"schema_version": "1.0",
            "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"), "stage_id": "expected-text",
            "source_lang": "en", "input_kind": "synthetic"}), encoding="utf-8")
        request["nodes"].append({"node_id": "extract", "command_kind": "source_text", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "manifest_path": str(root / "jobs" / "OTHER" / "manifest.json"),
                "stage_id": "retry-text", "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]})
        request["nodes"].append({"node_id": "review", "command_kind": "source_review", "depends_on": ["extract"],
            "request": {"schema_version": "1.0", "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"),
                "stage_id": "workflow-review", "candidate_stage_manifest_path": str(root / "placeholder.json"),
                "expected_inventory_path": str(root / "expected-inventory.json")},
            "input_refs": [{"target_field": "/candidate_stage_manifest_path", "node_id": "extract", "output_name": "stage-manifest.json"}]})
        request_path.write_text(json.dumps(request), encoding="utf-8")
        self.invoke("plan", request_path, 0)
        checkpoint = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "run", "--request", str(request_path), "--through", "register"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(checkpoint.returncode, 0, checkpoint.stdout + checkpoint.stderr)

        expected_text_request.write_text(json.dumps({"schema_version": "1.0",
            "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"), "stage_id": "expected-text",
            "source_lang": "en", "input_kind": "synthetic"}), encoding="utf-8")
        expected_text_result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "source_text.py"),
            "--request", str(expected_text_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(expected_text_result.returncode, 0, expected_text_result.stdout + expected_text_result.stderr)
        expected_candidates = json.loads((root / "jobs" / "SYNTH-001" / "source-stages" / "expected-text" / "candidates.json").read_text(encoding="utf-8"))
        (root / "expected-inventory.json").write_text(json.dumps(review_fixture.make_inventory(expected_candidates["source"]["sha256"], expected_candidates)), encoding="utf-8")

        run_dir = root / "jobs" / "workflow-runs" / "resume-001"
        record_path = run_dir / "run-manifest.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        extract = next(item for item in record["nodes"] if item["node_id"] == "extract")
        extract.update(status="running", attempt=1, code="attempt_started")
        record["manifest_sha256"] = hashlib.sha256((json.dumps({key: value for key, value in record.items() if key != "manifest_sha256"},
            ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()
        record_path.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        partial = root / "jobs" / "SYNTH-001" / "source-stages" / "retry-text"
        partial.mkdir(parents=True)
        sentinel = partial / "partial-output.tmp"
        sentinel.write_text("preserve interrupted stage", encoding="utf-8")

        completed = self.invoke("resume", request_path, 0)

        self.assertEqual(completed["status"], "complete")
        self.assertEqual(extract["attempt"], 1)  # The reloaded record remains the interrupted snapshot.
        updated = json.loads(record_path.read_text(encoding="utf-8"))
        item = next(item for item in updated["nodes"] if item["node_id"] == "extract")
        self.assertEqual(item["attempt"], 2)
        self.assertEqual(item["status"], "complete")
        self.assertTrue(sentinel.is_file())
        self.assertTrue((root / "jobs" / "SYNTH-001" / "source-stages" / "retry-text-r2" / "stage-manifest.json").is_file())
        attempt_request = json.loads(Path(item["request_path"]).read_text(encoding="utf-8"))
        self.assertEqual(attempt_request["stage_id"], "retry-text-r2")
        review_record = next(item for item in updated["nodes"] if item["node_id"] == "review")
        bound_review = json.loads(Path(review_record["request_path"]).read_text(encoding="utf-8"))
        self.assertEqual(bound_review["candidate_stage_manifest_path"], str(root / "jobs" / "SYNTH-001" / "source-stages" / "retry-text-r2" / "stage-manifest.json"))
        expected_dir = root / "jobs" / "SYNTH-001" / "source-stages" / "expected-text"
        recovered_dir = root / "jobs" / "SYNTH-001" / "source-stages" / "retry-text-r2"
        for name in ("raw/extraction.json", "candidates.json", "inventory.json", "preview.md"):
            self.assertEqual((recovered_dir / name).read_bytes(), (expected_dir / name).read_bytes(), name)

    def test_resume_recomputes_resigned_source_review_coverage(self) -> None:
        from tests.test_source_review_cli import SourceReviewCliTests

        root = self.temporary_root()
        fixture = SourceReviewCliTests()
        manifest, candidate_manifest, _, candidate = fixture.candidate_stage(root)
        expected_path = root / "expected-inventory.json"
        expected_path.write_text(json.dumps(fixture.make_inventory(candidate["source"]["sha256"], candidate)), encoding="utf-8")
        jobs = manifest.parent.parent
        request_path = root / "workflow-request.json"
        request_path.write_text(json.dumps({"schema_version": "1.0", "run_id": "review-integrity", "job_root": str(jobs),
            "policy_path": str(root / "policy.json"), "manifest_path": str(manifest), "cache_mode": "off",
            "nodes": [{"node_id": "review", "command_kind": "source_review", "depends_on": [],
                "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "workflow-review",
                    "candidate_stage_manifest_path": str(candidate_manifest), "expected_inventory_path": str(expected_path)},
                "input_refs": []}]}), encoding="utf-8")
        self.invoke("plan", request_path, 0)
        self.invoke("run", request_path, 0)

        stage_manifest = manifest.parent / "source-stages" / "workflow-review" / "stage-manifest.json"
        report_path = stage_manifest.parent / "coverage-report.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report["status"] = "tampered-but-resigned"
        report_path.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        fixture.rewrite_stage_outputs(stage_manifest)

        response = self.invoke("resume", request_path, 4)

        self.assertEqual(response["status"], "stale")
        self.assertEqual(response["nodes"][0]["status"], "stale")


if __name__ == "__main__":
    unittest.main()
