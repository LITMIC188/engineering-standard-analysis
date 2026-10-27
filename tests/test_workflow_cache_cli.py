"""Public CLI behavior for cross-run machine cache reuse."""

from __future__ import annotations

import json
import hashlib
from pathlib import Path
import subprocess
import sys
import unittest

import tests.test_workflow_cli as workflow_tests


class WorkflowCacheCliTests(unittest.TestCase):
    def test_plan_accepts_read_write_cache_mode(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        request_path, _ = helper.make_request(root)
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["cache_mode"] = "read_write"
        request_path.write_text(json.dumps(request), encoding="utf-8")

        response = helper.invoke("plan", request_path, 0)

        self.assertEqual(response["status"], "complete")
        run_manifest = root / "jobs" / "workflow-runs" / "resume-001" / "run-manifest.json"
        self.assertEqual(json.loads(run_manifest.read_text(encoding="utf-8"))["cache_mode"], "read_write")

    def test_new_run_reuses_typed_source_text_outputs_from_original_paths(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        request_path, source = helper.make_request(root)
        from tests.workflow_fixtures import text_pdf_pages

        source.write_bytes(text_pdf_pages([["1 Scope", "A synthetic clause has a stable text extraction."]]))
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["cache_mode"] = "read_write"
        request["nodes"].append({
            "node_id": "extract-cold",
            "command_kind": "source_text",
            "depends_on": ["register"],
            "request": {"schema_version": "1.0", "stage_id": "cold-text", "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}],
        })
        request_path.write_text(json.dumps(request), encoding="utf-8")

        helper.invoke("plan", request_path, 0)
        cold = helper.invoke("run", request_path, 0)
        cold_node = next(item for item in cold["nodes"] if item["node_id"] == "extract-cold")
        self.assertEqual(cold_node["status"], "complete")

        second_path = root / "workflow-request-second.json"
        second = {
            "schema_version": "1.0", "run_id": "second-run", "job_root": str(root / "jobs"),
            "policy_path": str(root / "policy.json"), "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"),
            "cache_mode": "read_write",
            "nodes": [{
                "node_id": "extract-warm", "command_kind": "source_text", "depends_on": [],
                "request": {"schema_version": "1.0", "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"),
                    "stage_id": "warm-text", "source_lang": "en", "input_kind": "synthetic"},
                "input_refs": [],
            }],
        }
        second_path.write_text(json.dumps(second), encoding="utf-8")
        helper.invoke("plan", second_path, 0)
        warm = helper.invoke("run", second_path, 0)

        warm_node = next(item for item in warm["nodes"] if item["node_id"] == "extract-warm")
        self.assertEqual(warm_node["cache_status"], "hit")
        self.assertEqual(warm_node["output_paths"], cold_node["output_paths"])
        self.assertEqual(warm_node["reused_from"]["run_id"], "resume-001")

    def test_changed_request_signature_misses_while_independent_branch_hits(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        request_path, source = helper.make_request(root)
        from tests.workflow_fixtures import text_pdf_pages

        source.write_bytes(text_pdf_pages([["1 Scope", "A synthetic clause has a stable text extraction."]]))
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["cache_mode"] = "read_write"
        request["nodes"].extend([
            {"node_id": "extract-a", "command_kind": "source_text", "depends_on": ["register"],
             "request": {"schema_version": "1.0", "stage_id": "cold-a", "source_lang": "en", "input_kind": "synthetic"},
             "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]},
            {"node_id": "extract-b", "command_kind": "source_text", "depends_on": ["register"],
             "request": {"schema_version": "1.0", "stage_id": "cold-b", "source_lang": "zh", "input_kind": "synthetic"},
             "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]},
        ])
        request_path.write_text(json.dumps(request), encoding="utf-8")
        helper.invoke("plan", request_path, 0)
        cold = helper.invoke("run", request_path, 0)
        cold_b = next(item for item in cold["nodes"] if item["node_id"] == "extract-b")

        warm_path = root / "workflow-request-changed.json"
        manifest_path = str(root / "jobs" / "SYNTH-001" / "manifest.json")
        warm_path.write_text(json.dumps({
            "schema_version": "1.0", "run_id": "changed-run", "job_root": str(root / "jobs"),
            "policy_path": str(root / "policy.json"), "manifest_path": manifest_path, "cache_mode": "read_write",
            "nodes": [
                {"node_id": "extract-a-new", "command_kind": "source_text", "depends_on": [],
                 "request": {"schema_version": "1.0", "manifest_path": manifest_path, "stage_id": "warm-a",
                     "source_lang": "fr", "input_kind": "synthetic"}, "input_refs": []},
                {"node_id": "extract-b-new", "command_kind": "source_text", "depends_on": [],
                 "request": {"schema_version": "1.0", "manifest_path": manifest_path, "stage_id": "warm-b",
                     "source_lang": "zh", "input_kind": "synthetic"}, "input_refs": []},
            ],
        }), encoding="utf-8")
        helper.invoke("plan", warm_path, 0)
        warm = helper.invoke("run", warm_path, 0)

        warm_a = next(item for item in warm["nodes"] if item["node_id"] == "extract-a-new")
        warm_b = next(item for item in warm["nodes"] if item["node_id"] == "extract-b-new")
        self.assertEqual(warm_a["cache_status"], "miss")
        self.assertEqual(warm_b["cache_status"], "hit")
        self.assertEqual(warm_b["output_paths"], cold_b["output_paths"])

    def test_cache_inspect_validates_a_cold_run_entry(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        request_path, source = helper.make_request(root)
        from tests.workflow_fixtures import text_pdf_pages

        source.write_bytes(text_pdf_pages([["1 Scope", "A synthetic clause is available for inspection."]]))
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["cache_mode"] = "read_write"
        request["nodes"].append({
            "node_id": "extract", "command_kind": "source_text", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "stage_id": "inspect-text", "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}],
        })
        request_path.write_text(json.dumps(request), encoding="utf-8")
        helper.invoke("plan", request_path, 0)
        helper.invoke("run", request_path, 0)

        result = subprocess.run([sys.executable, "-X", "utf8", str(workflow_tests.ROOT / "scripts" / "workflow_cache.py"),
            "inspect", "--request", str(request_path)], cwd=workflow_tests.ROOT, capture_output=True,
            text=True, encoding="utf-8", check=False)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        inspection = json.loads(result.stdout)
        self.assertEqual(inspection["status"], "complete")
        self.assertEqual(len(inspection["entries"]), 1)
        self.assertEqual(inspection["entries"][0]["status"], "valid")
        self.assertEqual(inspection["entries"][0]["original_run_id"], "resume-001")

    def test_source_pause_blocks_cached_stage_consumption(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        from tests.test_quality_control_cli import QualityControlCliTests

        quality = QualityControlCliTests()
        manifest, record_request, _, _, _ = quality.event_fixture(root)
        registration = json.loads(manifest.read_text(encoding="utf-8"))
        job_root = manifest.parent.parent
        policy_path = registration["policy_path"]

        def write_request(path: Path, run_id: str, stage_id: str) -> None:
            request = {
                "schema_version": "1.0", "run_id": run_id, "job_root": str(job_root),
                "policy_path": policy_path, "manifest_path": str(manifest), "cache_mode": "read_write",
                "nodes": [{"node_id": "extract", "command_kind": "source_text", "depends_on": [],
                    "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
                        "source_lang": "en", "input_kind": "synthetic"}, "input_refs": []}],
            }
            path.write_text(json.dumps(request), encoding="utf-8")

        cold_path = root / "cold-cache-request.json"
        write_request(cold_path, "cold-cache-run", "cached-before-pause")
        helper.invoke("plan", cold_path, 0)
        helper.invoke("run", cold_path, 0)
        quality.invoke(workflow_tests.ROOT / "scripts" / "quality_control.py", ["record", "--request", str(record_request)], 0)

        warm_path = root / "warm-cache-request.json"
        write_request(warm_path, "warm-cache-run", "cache-after-pause")
        helper.invoke("plan", warm_path, 0)
        blocked = helper.invoke("run", warm_path, 2)

        self.assertEqual(blocked["status"], "blocked")
        node = blocked["nodes"][0]
        self.assertEqual(node["cache_status"], "invalid")
        self.assertEqual(node["code"], "quality_paused")

    def test_corrupt_cache_record_is_invalid_and_preserved(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        request_path, source = helper.make_request(root)
        from tests.workflow_fixtures import text_pdf_pages

        source.write_bytes(text_pdf_pages([["1 Scope", "A stable source for cache corruption validation."]]))
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["cache_mode"] = "read_write"
        request["nodes"].append({
            "node_id": "extract", "command_kind": "source_text", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "stage_id": "cache-corrupt", "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}],
        })
        request_path.write_text(json.dumps(request), encoding="utf-8")
        helper.invoke("plan", request_path, 0)
        cold = helper.invoke("run", request_path, 0)
        cold_node = next(item for item in cold["nodes"] if item["node_id"] == "extract")
        cache_files = list((root / "jobs" / "workflow-cache").glob("*.json"))
        self.assertEqual(len(cache_files), 1)
        corrupt_bytes = b'{"schema_version":"1.0","corrupt":true}\n'
        cache_files[0].write_bytes(corrupt_bytes)

        second_path = root / "workflow-request-after-corruption.json"
        second = {
            "schema_version": "1.0", "run_id": "after-corruption", "job_root": str(root / "jobs"),
            "policy_path": str(root / "policy.json"), "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"),
            "cache_mode": "read_write",
            "nodes": [{"node_id": "extract-again", "command_kind": "source_text", "depends_on": [],
                "request": {"schema_version": "1.0", "manifest_path": str(root / "jobs" / "SYNTH-001" / "manifest.json"),
                    "stage_id": "cache-corrupt-again", "source_lang": "en", "input_kind": "synthetic"}, "input_refs": []}],
        }
        second_path.write_text(json.dumps(second), encoding="utf-8")
        helper.invoke("plan", second_path, 0)
        warm = helper.invoke("run", second_path, 0)

        warm_node = next(item for item in warm["nodes"] if item["node_id"] == "extract-again")
        self.assertEqual(warm["status"], "complete")
        self.assertEqual(warm_node["cache_status"], "invalid")
        self.assertNotEqual(warm_node["output_paths"], cold_node["output_paths"])
        self.assertEqual(cache_files[0].read_bytes(), corrupt_bytes)

    def test_source_ocr_controlled_outputs_are_reused_only_as_controlled(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        import tests.test_source_ocr_cli as ocr_tests

        ocr = ocr_tests.SourceOcrCliTests()
        _, jobs, _, _, _ = ocr.prepare_stage(root, input_kind="synthetic", stage_id="ocr-cold", page_count=2)
        backend = ocr.controlled_backend(root)
        manifest = jobs / "JOB-001" / "manifest.json"
        registration = json.loads(manifest.read_text(encoding="utf-8"))
        job_root = jobs / "JOB-001"
        policy_path = registration["policy_path"]

        def write_request(path: Path, run_id: str, stage_id: str, input_kind: str) -> None:
            path.write_text(json.dumps({
                "schema_version": "1.0", "run_id": run_id, "job_root": str(jobs),
                "policy_path": policy_path, "manifest_path": str(manifest), "cache_mode": "read_write",
                "nodes": [{"node_id": "ocr", "command_kind": "source_ocr", "depends_on": [],
                    "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
                        "backend_config_path": str(backend), "input_kind": input_kind}, "input_refs": []}],
            }), encoding="utf-8")

        cold_path = root / "ocr-workflow-cold.json"
        write_request(cold_path, "ocr-cold-run", "ocr-cold", "synthetic")
        helper.invoke("plan", cold_path, 0)
        cold = helper.invoke("run", cold_path, 0)
        warm_path = root / "ocr-workflow-warm.json"
        write_request(warm_path, "ocr-warm-run", "ocr-warm", "synthetic")
        helper.invoke("plan", warm_path, 0)
        warm = helper.invoke("run", warm_path, 0)

        cold_node, warm_node = cold["nodes"][0], warm["nodes"][0]
        self.assertEqual(cold_node["status"], "complete")
        self.assertEqual(warm_node["cache_status"], "hit")
        self.assertEqual(warm_node["output_paths"], cold_node["output_paths"])
        self.assertEqual(warm_node["reused_from"]["run_id"], "ocr-cold-run")
        candidates = json.loads(Path(warm_node["output_paths"]["candidates.json"]).read_text(encoding="utf-8"))
        self.assertEqual(candidates["producer"]["execution_kind"], "controlled_test")

    def test_articles_build_reuses_exact_translation_lineage_and_original_paths(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        from tests.workflow_fixtures import import_controlled_translation, prepare_ready_source

        manifest, candidate_manifest, advance_manifest, candidate = prepare_ready_source(root)
        block = candidate["blocks"][0]
        translation_stage = import_controlled_translation(root, manifest, candidate_manifest, advance_manifest,
            block, "受控翻译，保留 5 bar。", suffix="cache-lineage")
        jobs = manifest.parent.parent
        registration = json.loads(manifest.read_text(encoding="utf-8"))

        def write_request(path: Path, run_id: str, stage_id: str) -> None:
            path.write_text(json.dumps({
                "schema_version": "1.0", "run_id": run_id, "job_root": str(jobs),
                "policy_path": registration["policy_path"], "manifest_path": str(manifest), "cache_mode": "read_write",
                "nodes": [{"node_id": "articles", "command_kind": "articles_build", "depends_on": [],
                    "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
                        "candidate_stage_manifest_path": str(candidate_manifest),
                        "source_advance_manifest_path": str(advance_manifest),
                        "translation_stage_manifest_paths": [str(translation_stage)],
                        "expected_block_ids": [item["block_id"] for item in candidate["blocks"]],
                        "allow_controlled_test": True}, "input_refs": []}],
            }), encoding="utf-8")

        cold_path = root / "articles-workflow-cold.json"
        write_request(cold_path, "articles-cold-run", "articles-cold")
        helper.invoke("plan", cold_path, 0)
        cold = helper.invoke("run", cold_path, 0)
        warm_path = root / "articles-workflow-warm.json"
        write_request(warm_path, "articles-warm-run", "articles-warm")
        helper.invoke("plan", warm_path, 0)
        warm = helper.invoke("run", warm_path, 0)

        cold_node, warm_node = cold["nodes"][0], warm["nodes"][0]
        self.assertEqual(cold_node["status"], "complete")
        self.assertEqual(warm_node["cache_status"], "hit")
        self.assertEqual(warm_node["output_paths"], cold_node["output_paths"])
        self.assertEqual(warm_node["reused_from"]["run_id"], "articles-cold-run")
        report = json.loads(Path(warm_node["output_paths"]["translation-report.json"]).read_text(encoding="utf-8"))
        self.assertTrue(report["test_only"])
        self.assertEqual(report["blocks"][0]["translation_lineage"]["task_id"], "translation-fixture-cache-lineage")
        self.assertEqual(report["blocks"][0]["translation_lineage"]["attempt_id"], "issue8-attempt-cache-lineage")

    def test_changed_translation_raw_record_cannot_reuse_cached_articles(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        from tests.workflow_fixtures import import_controlled_translation, prepare_ready_source

        manifest, candidate_manifest, advance_manifest, candidate = prepare_ready_source(root)
        block = candidate["blocks"][0]
        translation_stage = import_controlled_translation(root, manifest, candidate_manifest, advance_manifest,
            block, "受控翻译，保留 5 bar。", suffix="raw-cache")
        import_record = json.loads(translation_stage.read_text(encoding="utf-8"))
        raw_path = next(Path(item["path"]) for item in import_record["inputs"] if item["role"] == "trace_raw_record")
        jobs = manifest.parent.parent
        registration = json.loads(manifest.read_text(encoding="utf-8"))

        def write_request(path: Path, run_id: str, stage_id: str) -> None:
            path.write_text(json.dumps({
                "schema_version": "1.0", "run_id": run_id, "job_root": str(jobs),
                "policy_path": registration["policy_path"], "manifest_path": str(manifest), "cache_mode": "read_write",
                "nodes": [{"node_id": "articles", "command_kind": "articles_build", "depends_on": [],
                    "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
                        "candidate_stage_manifest_path": str(candidate_manifest),
                        "source_advance_manifest_path": str(advance_manifest),
                        "translation_stage_manifest_paths": [str(translation_stage)],
                        "expected_block_ids": [item["block_id"] for item in candidate["blocks"]],
                        "allow_controlled_test": True}, "input_refs": []}],
            }), encoding="utf-8")

        cold_path = root / "articles-workflow-raw-cold.json"
        write_request(cold_path, "articles-raw-cold-run", "articles-raw-cold")
        helper.invoke("plan", cold_path, 0)
        helper.invoke("run", cold_path, 0)
        cache_files = list((jobs / "workflow-cache").glob("*.json"))
        self.assertEqual(len(cache_files), 1)
        cache_bytes = cache_files[0].read_bytes()
        raw_path.write_bytes(raw_path.read_bytes() + b" ")

        warm_path = root / "articles-workflow-raw-warm.json"
        write_request(warm_path, "articles-raw-warm-run", "articles-raw-warm")
        helper.invoke("plan", warm_path, 0)
        warm = helper.invoke("run", warm_path, 4)

        node = warm["nodes"][0]
        self.assertEqual(node["status"], "stale")
        self.assertNotEqual(node["cache_status"], "hit")
        self.assertEqual(node["code"], "stage_input_changed")
        self.assertEqual(cache_files[0].read_bytes(), cache_bytes)

    def test_translation_effort_change_misses_articles_but_keeps_independent_source_hit(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        from tests.workflow_fixtures import import_controlled_translation, prepare_ready_source

        manifest, candidate_manifest, advance_manifest, candidate = prepare_ready_source(root)
        block = candidate["blocks"][0]
        first_translation = import_controlled_translation(root, manifest, candidate_manifest, advance_manifest,
            block, "受控翻译，保留 5 bar。", suffix="effort-high")

        model, effort, task_id, attempt_id = "gpt-6.1-sol", "medium", "translation-effort-medium", "attempt-effort-medium"
        export_stage_id = "translation-export-effort-medium"
        export_request = root / "translation-export-effort-medium.json"
        export_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
            "stage_id": export_stage_id, "source_advance_manifest_path": str(advance_manifest),
            "candidate_stage_manifest_path": str(candidate_manifest), "block_ids": [block["block_id"]],
            "task_id": task_id, "context_block_ids": [], "task_kind": "translation",
            "expected_producer": {"model": model, "effort": effort, "role": "translator"},
            "allow_controlled_test": True}), encoding="utf-8")
        export_result = subprocess.run([sys.executable, "-X", "utf8", str(workflow_tests.ROOT / "scripts" / "workflow_task.py"),
            "export", "--request", str(export_request)], cwd=workflow_tests.ROOT, capture_output=True,
            text=True, encoding="utf-8", check=False)
        self.assertEqual(export_result.returncode, 0, export_result.stdout + export_result.stderr)
        task_stage = manifest.parent / "workflow-stages" / export_stage_id
        task = json.loads((task_stage / "task.json").read_text(encoding="utf-8"))
        translation_result = {"block_id": block["block_id"], "translation": "受控翻译，保留 5 bar。"}
        canonical = lambda value: (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        result_hash = hashlib.sha256(canonical(translation_result)).hexdigest()
        task_ref = "codex-agent:effort-medium-cache-fixture"
        raw = {"task_ref": task_ref, "turn_or_call_id": "effort-medium-call", "model": model, "effort": effort,
            "task_id": task_id, "task_kind": "translation", "request_sha256": task["request_sha256"],
            "result_content_sha256": result_hash, "evidence_kind": "test_only"}
        raw_path = root / "effort-medium-raw.json"
        raw_path.write_bytes(canonical(raw))
        trace = {"schema_version": "1.0", "capture_method": "codex_subagent_tool", "task_ref": task_ref,
            "turn_or_call_id": raw["turn_or_call_id"], "captured_at": "2026-10-23T00:00:00Z", "model": model,
            "effort": effort, "task_id": task_id, "task_kind": "translation", "request_sha256": task["request_sha256"],
            "result_content_sha256": result_hash, "evidence_kind": "test_only",
            "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
        trace_path = root / "effort-medium-trace.json"
        trace_path.write_bytes(canonical(trace))
        result_path = root / "effort-medium-result.json"
        result_path.write_bytes(canonical({"schema_version": "1.0", "task_id": task_id, "task_kind": "translation",
            "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
            "producer": {"execution_kind": "controlled_test", "model": model, "effort": effort, "task_ref": task_ref},
            "result": translation_result, "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
                "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}))
        import_request = root / "translation-import-effort-medium.json"
        import_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
            "stage_id": "translation-import-effort-medium", "task_stage_manifest_path": str(task_stage / "stage-manifest.json"),
            "result_path": str(result_path), "attempt_id": attempt_id, "allow_controlled_test": True}), encoding="utf-8")
        import_result = subprocess.run([sys.executable, "-X", "utf8", str(workflow_tests.ROOT / "scripts" / "workflow_task.py"),
            "import", "--request", str(import_request)], cwd=workflow_tests.ROOT, capture_output=True,
            text=True, encoding="utf-8", check=False)
        self.assertEqual(import_result.returncode, 0, import_result.stdout + import_result.stderr)
        second_translation = manifest.parent / "workflow-stages" / "translation-import-effort-medium" / "stage-manifest.json"
        jobs = manifest.parent.parent
        registration = json.loads(manifest.read_text(encoding="utf-8"))

        def write_request(path: Path, run_id: str, text_stage: str, article_stage: str, translation_path: Path) -> None:
            path.write_text(json.dumps({"schema_version": "1.0", "run_id": run_id, "job_root": str(jobs),
                "policy_path": registration["policy_path"], "manifest_path": str(manifest), "cache_mode": "read_write",
                "nodes": [
                    {"node_id": "extract", "command_kind": "source_text", "depends_on": [],
                     "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": text_stage,
                         "source_lang": "en", "input_kind": "synthetic"}, "input_refs": []},
                    {"node_id": "articles", "command_kind": "articles_build", "depends_on": [],
                     "request": {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": article_stage,
                         "candidate_stage_manifest_path": str(candidate_manifest), "source_advance_manifest_path": str(advance_manifest),
                         "translation_stage_manifest_paths": [str(translation_path)],
                         "expected_block_ids": [item["block_id"] for item in candidate["blocks"]],
                         "allow_controlled_test": True}, "input_refs": []},
                ]}), encoding="utf-8")

        cold_path = root / "effort-workflow-cold.json"
        write_request(cold_path, "effort-cold-run", "cache-text-cold", "cache-articles-cold", first_translation)
        helper.invoke("plan", cold_path, 0)
        cold = helper.invoke("run", cold_path, 0)
        warm_path = root / "effort-workflow-warm.json"
        write_request(warm_path, "effort-warm-run", "cache-text-warm", "cache-articles-warm", second_translation)
        helper.invoke("plan", warm_path, 0)
        warm = helper.invoke("run", warm_path, 0)

        cold_extract = next(item for item in cold["nodes"] if item["node_id"] == "extract")
        warm_extract = next(item for item in warm["nodes"] if item["node_id"] == "extract")
        warm_articles = next(item for item in warm["nodes"] if item["node_id"] == "articles")
        self.assertEqual(warm_extract["cache_status"], "hit")
        self.assertEqual(warm_extract["output_paths"], cold_extract["output_paths"])
        self.assertEqual(warm_articles["cache_status"], "miss")
        self.assertNotEqual(warm_articles["output_paths"], next(item for item in cold["nodes"] if item["node_id"] == "articles")["output_paths"])
        report = json.loads(Path(warm_articles["output_paths"]["translation-report.json"]).read_text(encoding="utf-8"))
        lineage = report["blocks"][0]["translation_lineage"]
        self.assertEqual(lineage["task_id"], task_id)
        self.assertEqual(lineage["attempt_id"], attempt_id)
        self.assertEqual(lineage["producer"]["effort"], effort)

    def test_identical_source_is_not_reused_across_distinct_jobs(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        request_path, source = helper.make_request(root)
        from tests.workflow_fixtures import text_pdf_pages

        source.write_bytes(text_pdf_pages([["1 Scope", "Identical source bytes, separate registered jobs."]]))
        original = json.loads(request_path.read_text(encoding="utf-8"))

        def write_request(path: Path, run_id: str, job_id: str, standard_id: str, stage_id: str) -> None:
            register = json.loads(json.dumps(original["nodes"][0]))
            register["request"]["job_id"] = job_id
            register["request"]["standard_id"] = standard_id
            register["request"]["edition"] = f"{standard_id}-edition"
            path.write_text(json.dumps({"schema_version": "1.0", "run_id": run_id, "job_root": original["job_root"],
                "policy_path": original["policy_path"], "cache_mode": "read_write",
                "nodes": [register, {"node_id": "extract", "command_kind": "source_text", "depends_on": ["register"],
                    "request": {"schema_version": "1.0", "stage_id": stage_id, "source_lang": "en", "input_kind": "synthetic"},
                    "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]}]}),
                encoding="utf-8")

        first_path = root / "job-a-workflow.json"
        write_request(first_path, "job-a-run", "SYNTH-A", "SYNTHETIC-STD-A", "job-a-text")
        helper.invoke("plan", first_path, 0)
        first = helper.invoke("run", first_path, 0)
        second_path = root / "job-b-workflow.json"
        write_request(second_path, "job-b-run", "SYNTH-B", "SYNTHETIC-STD-B", "job-b-text")
        helper.invoke("plan", second_path, 0)
        second = helper.invoke("run", second_path, 0)

        first_node = next(item for item in first["nodes"] if item["node_id"] == "extract")
        second_node = next(item for item in second["nodes"] if item["node_id"] == "extract")
        self.assertEqual(first_node["cache_status"], "miss")
        self.assertEqual(second_node["cache_status"], "miss")
        self.assertNotEqual(first_node["cache_key"], second_node["cache_key"])
        self.assertNotEqual(first_node["output_paths"]["stage-manifest.json"], second_node["output_paths"]["stage-manifest.json"])

    def test_self_hashed_cache_record_with_unknown_fields_is_rejected(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        request_path, source = helper.make_request(root)
        from tests.workflow_fixtures import text_pdf_pages

        source.write_bytes(text_pdf_pages([["1 Scope", "Cache entry schemas reject unknown fields."]]))
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["cache_mode"] = "read_write"
        request["nodes"].append({"node_id": "extract", "command_kind": "source_text", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "stage_id": "schema-cold", "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]})
        request_path.write_text(json.dumps(request), encoding="utf-8")
        helper.invoke("plan", request_path, 0)
        helper.invoke("run", request_path, 0)
        cache_file = next((root / "jobs" / "workflow-cache").glob("*.json"))
        record = json.loads(cache_file.read_text(encoding="utf-8"))
        record["unrecognized_field"] = "must not be accepted"
        unsigned = {key: value for key, value in record.items() if key != "manifest_sha256"}
        serialized = (json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        record["manifest_sha256"] = hashlib.sha256(serialized).hexdigest()
        cache_file.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")

        warm_path = root / "workflow-request-unknown-field.json"
        warm = json.loads(json.dumps(request))
        warm["run_id"] = "unknown-field-run"
        warm["nodes"][-1]["request"]["stage_id"] = "schema-warm"
        warm_path.write_text(json.dumps(warm), encoding="utf-8")
        helper.invoke("plan", warm_path, 0)
        result = helper.invoke("run", warm_path, 0)

        node = next(item for item in result["nodes"] if item["node_id"] == "extract")
        self.assertEqual(node["status"], "complete")
        self.assertEqual(node["cache_status"], "invalid")
        self.assertEqual(node["code"], "complete")
        self.assertEqual(cache_file.read_text(encoding="utf-8"),
            json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")

    def test_non_directory_cache_path_is_preserved_and_stage_runs_cold(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        request_path, source = helper.make_request(root)
        from tests.workflow_fixtures import text_pdf_pages

        source.write_bytes(text_pdf_pages([["1 Scope", "Cache storage path must remain job-root contained."]]))
        sentinel = b"user-owned workflow-cache path evidence\n"
        cache_path = root / "jobs" / "workflow-cache"
        cache_path.write_bytes(sentinel)
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["cache_mode"] = "read_write"
        request["nodes"].append({"node_id": "extract", "command_kind": "source_text", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "stage_id": "unsafe-cache-root", "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]})
        request_path.write_text(json.dumps(request), encoding="utf-8")

        helper.invoke("plan", request_path, 0)
        result = helper.invoke("run", request_path, 0)

        node = next(item for item in result["nodes"] if item["node_id"] == "extract")
        self.assertEqual(result["status"], "complete")
        self.assertEqual(node["status"], "complete")
        self.assertEqual(node["cache_status"], "invalid")
        self.assertTrue(Path(node["output_paths"]["stage-manifest.json"]).is_file())
        self.assertEqual(cache_path.read_bytes(), sentinel)

    def test_cache_record_cannot_claim_new_signature_for_original_english_request(self) -> None:
        helper = workflow_tests.WorkflowCliTests()
        self.addCleanup(helper.doCleanups)
        root = helper.temporary_root()
        request_path, source = helper.make_request(root)
        from tests.workflow_fixtures import text_pdf_pages

        source.write_bytes(text_pdf_pages([["1 Scope", "Language is part of the extraction signature."]]))
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["cache_mode"] = "read_write"
        request["nodes"].append({"node_id": "extract", "command_kind": "source_text", "depends_on": ["register"],
            "request": {"schema_version": "1.0", "stage_id": "signature-en", "source_lang": "en", "input_kind": "synthetic"},
            "input_refs": [{"target_field": "/manifest_path", "node_id": "register", "output_name": "manifest.json"}]})
        request_path.write_text(json.dumps(request), encoding="utf-8")
        helper.invoke("plan", request_path, 0)
        cold = helper.invoke("run", request_path, 0)
        cold_node = next(item for item in cold["nodes"] if item["node_id"] == "extract")
        cache_root = root / "jobs" / "workflow-cache"
        english_entry_path = cache_root / f"{cold_node['cache_key']}.json"
        manifest_path = root / "jobs" / "SYNTH-001" / "manifest.json"
        french_request = {"schema_version": "1.0", "run_id": "signature-fr-cold-run", "job_root": str(root / "jobs"),
            "policy_path": str(root / "policy.json"), "manifest_path": str(manifest_path), "cache_mode": "read_write",
            "nodes": [{"node_id": "extract", "command_kind": "source_text", "depends_on": [],
                "request": {"schema_version": "1.0", "manifest_path": str(manifest_path), "stage_id": "signature-fr-cold",
                    "source_lang": "fr", "input_kind": "synthetic"}, "input_refs": []}]}
        french_path = root / "workflow-request-fr-cold.json"
        french_path.write_text(json.dumps(french_request), encoding="utf-8")
        helper.invoke("plan", french_path, 0)
        french_cold = helper.invoke("run", french_path, 0)
        french_node = french_cold["nodes"][0]
        french_entry_path = cache_root / f"{french_node['cache_key']}.json"
        french_entry = json.loads(french_entry_path.read_text(encoding="utf-8"))
        english_entry = json.loads(english_entry_path.read_text(encoding="utf-8"))

        for key in ("original_run_id", "original_node_id", "original_request_path", "original_request_sha256",
                    "original_elapsed_ms", "output_paths", "output_sha256"):
            french_entry[key] = english_entry[key]
        unsigned = {key: value for key, value in french_entry.items() if key != "manifest_sha256"}
        french_entry["manifest_sha256"] = hashlib.sha256((json.dumps(unsigned, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")) + "\n").encode("utf-8")).hexdigest()
        forged_bytes = json.dumps(french_entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        french_entry_path.write_text(forged_bytes, encoding="utf-8")

        warm_request = json.loads(json.dumps(french_request))
        warm_request["run_id"] = "signature-fr-warm-run"
        warm_request["nodes"][0]["request"]["stage_id"] = "signature-fr-warm"
        warm_path = root / "workflow-request-fr-warm.json"
        warm_path.write_text(json.dumps(warm_request), encoding="utf-8")
        helper.invoke("plan", warm_path, 0)
        warm = helper.invoke("run", warm_path, 0)

        warm_node = next(item for item in warm["nodes"] if item["node_id"] == "extract")
        self.assertEqual(warm_node["status"], "complete")
        self.assertNotEqual(warm_node["cache_status"], "hit")
        self.assertNotEqual(warm_node["output_paths"], cold_node["output_paths"])
        self.assertNotEqual(warm_node["output_paths"], french_node["output_paths"])
        self.assertEqual(french_entry_path.read_text(encoding="utf-8"), forged_bytes)


if __name__ == "__main__":
    import unittest

    unittest.main()
