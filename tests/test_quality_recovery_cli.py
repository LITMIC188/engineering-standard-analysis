"""Public CLI tests for controlled quality rechecks and resolutions."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from tests import test_quality_control_cli as qc_fixtures
CLI=qc_fixtures.CLI
ROOT=qc_fixtures.ROOT
sys.path.insert(0, str(ROOT / "scripts"))


class QualityRecoveryCliTests(unittest.TestCase):
    def invoke(self, args: list[str], expected: int) -> dict:
        return qc_fixtures.QualityControlCliTests().invoke(CLI, args, expected)

    def model_task_fixture(self, root: Path, *, population_count: int = 12):
        helper = qc_fixtures.QualityControlCliTests()
        manifest, record_request, _, _, _ = helper.event_fixture(root, stage_kind="source", defect="unknown", population_count=population_count)
        self.invoke(["record", "--request", str(record_request)], 0)
        status = self.invoke(["status", "--request", str(root / "quality-status.json")], 0)
        request = root / "model-task-export.json"
        request.write_text(json.dumps({
            "schema_version": "1.0", "manifest_path": str(manifest),
            "stage_id": "model-task-export", "stage_kind": "source",
            "pause_event_ids": status["pause_event_ids"],
            "revision_candidate_path": status["events"][0]["target_stage_manifest_path"],
            "model_task_id": "fixture-model-task",
            "expected_model_producer": {"model": "fixture-model", "effort": "medium", "role": "quality_reviewer"},
            "allow_controlled_test": True,
        }), encoding="utf-8")
        self.assertEqual(self.invoke(["recheck", "--request", str(request)], 2)["code"], "waiting_model")
        from workflow_contract import validate_workflow_stage
        stage_manifest = manifest.parent / "workflow-stages" / "model-task-export" / "stage-manifest.json"
        stage = validate_workflow_stage(stage_manifest, expected_stage_type="quality_recheck", allow_controlled_test=True)
        task = json.loads(stage["output_paths"]["recheck-model-task.json"].read_text(encoding="utf-8"))
        return manifest, status, stage_manifest, task

    def model_result(self, root: Path, task: dict, *, trace: bool = True,
                     transform_result=None, producer_changes: dict | None = None) -> Path:
        import hashlib
        from job_contract import canonical_json
        rows = []
        for item in task["context"]["items"]:
            checks = [{"category": category, "status": "checked", "findings": []}
                      for category in task["context"]["check_categories"]]
            rows.append({"item_id": item["item_id"], "checks": checks})
        result_body = {"items": rows}
        if transform_result is not None:
            result_body = transform_result(task, result_body)
        trace_ref = []
        task_ref = "codex-agent:quality-recheck-fixture"
        if trace:
            trace_base = {
                "task_ref": task_ref, "turn_or_call_id": "quality-recheck-call",
                "model": task["expected_producer"]["model"], "effort": task["expected_producer"]["effort"],
                "task_id": task["task_id"], "task_kind": task["task_kind"],
                "request_sha256": task["request_sha256"],
                "result_content_sha256": hashlib.sha256(canonical_json(result_body)).hexdigest(),
                "evidence_kind": "test_only",
            }
            raw_path = root / "model-raw-record.json"
            raw_path.write_bytes(canonical_json(trace_base))
            trace_doc = {"schema_version": "1.0", "capture_method": "codex_subagent_tool", **trace_base,
                         "captured_at": "2026-10-23T00:00:00Z",
                         "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
            trace_path = root / "model-trace.json"
            trace_path.write_bytes(canonical_json(trace_doc))
            trace_ref = [{"kind": "codex_task_trace", "path": str(trace_path),
                          "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}]
        producer = {"execution_kind": "controlled_test", "model": task["expected_producer"]["model"],
                    "effort": task["expected_producer"]["effort"], "task_ref": task_ref}
        if producer_changes:
            producer.update(producer_changes)
        result_doc = {
            "schema_version": "1.0", "task_id": task["task_id"], "task_kind": task["task_kind"],
            "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
            "producer": producer, "result": result_body, "evidence_refs": trace_ref,
        }
        result_path = root / "model-result.json"
        result_path.write_bytes(canonical_json(result_doc))
        return result_path

    def model_import_request(self, root: Path, manifest: Path, status: dict,
                             task_stage: Path, result_path: Path, stage_id: str) -> Path:
        request = root / f"{stage_id}-request.json"
        request.write_text(json.dumps({
            "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
            "stage_kind": "source", "pause_event_ids": status["pause_event_ids"],
            "revision_candidate_path": status["events"][0]["target_stage_manifest_path"],
            "model_task_stage_manifest_path": str(task_stage), "model_result_path": str(result_path),
            "allow_controlled_test": True,
        }), encoding="utf-8")
        return request

    def test_unknown_recheck_exports_full_population_model_task(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            helper = qc_fixtures.QualityControlCliTests()
            manifest, record_request, _, _, _ = helper.event_fixture(root, stage_kind="source", defect="unknown", population_count=12)
            self.invoke(["record", "--request", str(record_request)], 0)
            status = self.invoke(["status", "--request", str(root / "quality-status.json")], 0)
            event = status["events"][0]
            request = root / "quality-recheck-model.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "unknown-model-recheck", "stage_kind": "source",
                "pause_event_ids": status["pause_event_ids"],
                "revision_candidate_path": event["target_stage_manifest_path"],
                "model_task_id": "unknown-model-task",
                "expected_model_producer": {"model": "test-model", "effort": "medium", "role": "quality_reviewer"},
                "allow_controlled_test": True,
            }), encoding="utf-8")

            result = self.invoke(["recheck", "--request", str(request)], 2)

            self.assertEqual(result["code"], "waiting_model")
            stage_path = manifest.parent / "workflow-stages" / "unknown-model-recheck" / "stage-manifest.json"
            from workflow_contract import validate_workflow_stage
            stage = validate_workflow_stage(stage_path, expected_stage_type="quality_recheck", allow_controlled_test=True)
            report = json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            task = json.loads(stage["output_paths"]["recheck-model-task.json"].read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "waiting_model")
            self.assertEqual([item["item_id"] for item in task["context"]["items"]], report["population_ids"])
            self.assertEqual(task["context"]["check_categories"], ["condition", "exception", "negation", "number", "obligation", "reference", "source", "unit"])

    def test_scanned_source_number_pause_exports_model_task_with_page_image_locator(self):
        import hashlib
        from job_contract import hash_file
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            from tests.test_source_ocr_cli import SourceOcrCliTests
            ocr_helper = SourceOcrCliTests()
            _, _, ocr_request, ocr_stage, _ = ocr_helper.prepare_stage(root, stage_id="ocr-for-quality", page_count=1)
            ocr_helper.controlled_backend(root)
            ocr_helper.replace_worker(root,
                "import json,sys\nrequest=json.load(sys.stdin)\n"
                "print(json.dumps({'schema_version':'1.0','component':'controlled-test-worker','component_version':'1','page':request['page'],'status':'ok','result':[{'text':'Pressure 5 psi','confidence':0.99,'bbox':[10,10,200,30]}]}))\n")
            ocr_helper.invoke(ocr_request, expected=0)
            manifest = root / "jobs" / "JOB-001" / "manifest.json"
            candidate_manifest = ocr_stage / "stage-manifest.json"
            candidate = json.loads((ocr_stage / "candidates.json").read_text(encoding="utf-8"))
            from tests.test_source_review_cli import SourceReviewCliTests
            risk = {"schema_version":"1.0", "source_sha256":candidate["source"]["sha256"],
                    "blocks":[{"block_id":block["block_id"],"risk_tier":"ordinary","rationale":"synthetic OCR fixture"} for block in candidate["blocks"]]}
            _, review_dir = SourceReviewCliTests().run_review(root, "review-ocr-for-quality", manifest,
                candidate_manifest, candidate, risk_map=risk)
            review_manifest = review_dir / "stage-manifest.json"
            from tests.test_sampling_cli import SamplingCliTests
            _, sampling_dir = SamplingCliTests().invoke(root, manifest, candidate_manifest, review_manifest,
                "sample-scanned-source", stage_kind="source")
            sample_manifest = sampling_dir / "stage-manifest.json"
            plan = json.loads((sampling_dir / "sampling-plan.json").read_text(encoding="utf-8"))
            candidate_stage_record = json.loads(candidate_manifest.read_text(encoding="utf-8"))
            event_evidence = root / "number-evidence.txt"
            event_evidence.write_text("controlled number pause on synthetic scan", encoding="utf-8")
            event = {"schema_version":"1.0", "manifest_path":str(manifest), "event_id":"scanned-number-pause",
                "stage_kind":"source", "phase_revision":candidate_stage_record["manifest_sha256"],
                "population_sha256":plan["population_sha256"], "sampling_plan_sha256":hash_file(sampling_dir / "sampling-plan.json"),
                "sampling_stage_manifest_path":str(sample_manifest), "target_stage_manifest_path":str(candidate_manifest),
                "item_id":plan["union_ids"][0], "defect_type":"number",
                "evidence":{"path":str(event_evidence),"sha256":hash_file(event_evidence)},
                "actor":"synthetic-test-actor", "occurred_at":"2026-10-23T00:06:00Z", "evidence_kind":"test_only"}
            event_request = root / "scanned-number-event.json"
            event_request.write_text(json.dumps(event), encoding="utf-8")
            self.invoke(["record", "--request", str(event_request)], 0)
            (root / "quality-status.json").write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest), "stage_kind":"source"}), encoding="utf-8")
            status = self.invoke(["status", "--request", str(root / "quality-status.json")], 0)
            recheck_request = root / "scanned-number-recheck.json"
            recheck_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest),
                "stage_id":"scanned-number-model-task", "stage_kind":"source", "pause_event_ids":status["pause_event_ids"],
                "revision_candidate_path":str(candidate_manifest), "model_task_id":"scanned-number-model-task",
                "expected_model_producer":{"model":"fixture-model","effort":"medium","role":"quality_reviewer"},
                "allow_controlled_test":True}), encoding="utf-8")

            response = self.invoke(["recheck", "--request", str(recheck_request)], 2)

            self.assertEqual(response["code"], "waiting_model")
            from workflow_contract import validate_workflow_stage
            stage = validate_workflow_stage(Path(response["stage_manifest"]), expected_stage_type="quality_recheck", allow_controlled_test=True)
            report = json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            task = json.loads(stage["output_paths"]["recheck-model-task.json"].read_text(encoding="utf-8"))
            self.assertTrue(all(item["source_text"] is None for item in task["context"]["items"]))
            self.assertIn("number", task["context"]["check_categories"])
            image_locator = task["context"]["items"][0]["source_locator"]
            self.assertEqual(image_locator["image_sha256"], candidate["pages"][0]["image_sha256"])
            self.assertEqual(hash_file(Path(image_locator["image_path"])), image_locator["image_sha256"])
            self.assertEqual(report["status"], "waiting_model")
            result_path = self.model_result(root, task)
            import_request = self.model_import_request(root, manifest, status, Path(response["stage_manifest"]),
                result_path, "scanned-number-model-clear")
            imported = self.invoke(["recheck", "--request", str(import_request)], 2)
            self.assertEqual(imported["code"], "recheck_requires_review")
            imported_stage = validate_workflow_stage(Path(imported["stage_manifest"]), expected_stage_type="quality_recheck", allow_controlled_test=True)
            imported_report = json.loads(imported_stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            self.assertEqual(imported_report["model_recheck"]["status"], "clear")
            self.assertTrue(imported_report["resolution_eligible"])
            self.assertTrue(all(item["status"] == "clear" for item in imported_report["items"]))
            review_scope = json.loads(imported_stage["output_paths"]["required-human-review.json"].read_text(encoding="utf-8"))
            review_evidence = root / "scanned-source-human-review.txt"
            review_evidence.write_text("synthetic full-page source review", encoding="utf-8")
            accepted = imported_report["accepted_revision"]
            accepted_hashes = {item["item_id"]: item["sha256"] for item in accepted["item_content_sha256"]}
            category_by_item = {item["item_id"]: item["required_categories"] for item in review_scope["required_categories_by_item"]}
            reviewers = [{"item_id": item_id, "review_categories": category_by_item[item_id], "verdict": "accepted",
                          "reviewer": "synthetic-source-reviewer", "reviewed_at": "2026-10-23T00:07:00Z",
                          "evidence": {"path": str(review_evidence), "sha256": hash_file(review_evidence)},
                          "evidence_kind": "test_only", "revision_content_sha256": accepted_hashes[item_id],
                          "recheck_report_sha256": hash_file(imported_stage["output_paths"]["recheck-report.json"])}
                         for item_id in review_scope["required_item_ids"]]
            resume = root / "scanned-source-resume.json"
            pause_event = status["events"][0]
            resume.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest), "stage_kind":"source",
                "stage_id":"scanned-number-resume", "recheck_stage_manifest_path":imported["stage_manifest"],
                "pause_event_refs":[{"event_id":pause_event["event_id"],"event_sha256":pause_event["event_sha256"]}],
                "accepted_revision":{"kind":"source_candidate", "manifest_path":accepted["manifest_path"],
                    "manifest_sha256":accepted["manifest_sha256"], "candidates_sha256":accepted["candidates_sha256"],
                    "content_sha256":accepted["content_sha256"]}, "reviewer_events":reviewers, "allow_controlled_test":True}), encoding="utf-8")
            resumed = self.invoke(["resume", "--request", str(resume)], 0)
            self.assertEqual(resumed["code"], "resumed")

    def test_recheck_imports_trace_bound_full_population_model_result(self):
        import hashlib
        from job_contract import canonical_json
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            helper = qc_fixtures.QualityControlCliTests()
            manifest, record_request, _, _, _ = helper.event_fixture(root, stage_kind="source", defect="unknown", population_count=12)
            self.invoke(["record", "--request", str(record_request)], 0)
            status = self.invoke(["status", "--request", str(root / "quality-status.json")], 0)
            first_request = root / "first-recheck.json"
            first_request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "model-result-first-recheck", "stage_kind": "source",
                "pause_event_ids": status["pause_event_ids"],
                "revision_candidate_path": status["events"][0]["target_stage_manifest_path"],
                "model_task_id": "model-result-task",
                "expected_model_producer": {"model": "fixture-model", "effort": "medium", "role": "quality_reviewer"},
                "allow_controlled_test": True,
            }), encoding="utf-8")
            first = self.invoke(["recheck", "--request", str(first_request)], 2)
            self.assertEqual(first["code"], "waiting_model")
            first_stage = manifest.parent / "workflow-stages" / "model-result-first-recheck" / "stage-manifest.json"
            from workflow_contract import validate_workflow_stage
            stage = validate_workflow_stage(first_stage, expected_stage_type="quality_recheck", allow_controlled_test=True)
            task = json.loads(stage["output_paths"]["recheck-model-task.json"].read_text(encoding="utf-8"))
            checks = [{"category": category, "status": "checked", "findings": []}
                      for category in task["context"]["check_categories"]]
            result_body = {"items": [{"item_id": item["item_id"], "checks": checks}
                                     for item in task["context"]["items"]]}
            trace_base = {
                "task_ref": "codex-agent:quality-recheck-fixture", "turn_or_call_id": "quality-recheck-call",
                "model": "fixture-model", "effort": "medium", "task_id": task["task_id"],
                "task_kind": "semantic_review", "request_sha256": task["request_sha256"],
                "result_content_sha256": hashlib.sha256(canonical_json(result_body)).hexdigest(),
                "evidence_kind": "test_only",
            }
            raw_path = root / "model-raw-record.json"
            raw_path.write_bytes(canonical_json(trace_base))
            trace = {"schema_version": "1.0", "capture_method": "codex_subagent_tool", **trace_base,
                     "captured_at": "2026-10-23T00:00:00Z",
                     "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
            trace_path = root / "model-trace.json"
            trace_path.write_bytes(canonical_json(trace))
            result_doc = {
                "schema_version": "1.0", "task_id": task["task_id"], "task_kind": task["task_kind"],
                "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
                "producer": {"execution_kind": "controlled_test", "model": "fixture-model",
                             "effort": "medium", "task_ref": trace_base["task_ref"]},
                "result": result_body,
                "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
                                   "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}],
            }
            result_path = root / "model-result.json"
            result_path.write_bytes(canonical_json(result_doc))
            import_request = root / "result-import-recheck.json"
            import_request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "model-result-import-recheck", "stage_kind": "source",
                "pause_event_ids": status["pause_event_ids"],
                "revision_candidate_path": status["events"][0]["target_stage_manifest_path"],
                "model_task_stage_manifest_path": str(first_stage), "model_result_path": str(result_path),
                "allow_controlled_test": True,
            }), encoding="utf-8")

            imported = self.invoke(["recheck", "--request", str(import_request)], 2)

            self.assertEqual(imported["code"], "recheck_requires_review")
            second_stage = manifest.parent / "workflow-stages" / "model-result-import-recheck" / "stage-manifest.json"
            second = validate_workflow_stage(second_stage, expected_stage_type="quality_recheck", allow_controlled_test=True)
            report = json.loads(second["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            self.assertEqual(report["model_recheck"]["status"], "clear")
            self.assertEqual(report["model_recheck"]["population_ids"], [item["item_id"] for item in task["context"]["items"]])

    def test_model_result_without_trace_stays_waiting(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            manifest, status, task_stage, task = self.model_task_fixture(root)
            result_path = self.model_result(root, task, trace=False)
            request = self.model_import_request(root, manifest, status, task_stage, result_path, "model-result-no-trace")

            result = self.invoke(["recheck", "--request", str(request)], 2)

            self.assertEqual(result["code"], "waiting_model")
            from workflow_contract import validate_workflow_stage
            stage = validate_workflow_stage(Path(result["stage_manifest"]), expected_stage_type="quality_recheck", allow_controlled_test=True)
            report = json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "waiting_model")
            self.assertEqual(report["model_recheck"]["execution_evidence_status"], "not_observed")
            self.assertFalse(report["resolution_eligible"])

    def test_model_result_rejects_incomplete_population_categories_and_wrong_producer(self):
        from workflow_contract import WorkflowError
        variants = ("missing_category", "wrong_producer")
        for variant in variants:
            with self.subTest(variant=variant), tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
                root = Path(td)
                manifest, status, task_stage, task = self.model_task_fixture(root)
                producer_changes = {"model": "unrequested-model"} if variant == "wrong_producer" else None
                if variant == "missing_category":
                    def omit_category(current_task, body):
                        body["items"][0]["checks"].pop()
                        return body
                    result_path = self.model_result(root, task, transform_result=omit_category)
                else:
                    result_path = self.model_result(root, task, producer_changes=producer_changes)
                request = self.model_import_request(root, manifest, status, task_stage, result_path, f"model-result-{variant}")

                result = self.invoke(["recheck", "--request", str(request)], 3)

                self.assertIn(result["code"], {"model_result_scope_mismatch", "producer_mismatch"})

    def test_model_result_rejects_invalid_spans_and_new_findings_block_recovery(self):
        import hashlib
        from job_contract import hash_file
        variants = ("bad_span", "finding")
        for variant in variants:
            with self.subTest(variant=variant), tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
                root = Path(td)
                manifest, status, task_stage, task = self.model_task_fixture(root)
                def add_finding(current_task, body):
                    item = current_task["context"]["items"][0]
                    category = current_task["context"]["check_categories"][0]
                    source = item["source_text"]
                    revision = item["revision_text"]
                    source_span = {"start": 0, "end": 1, "quote": source[0]}
                    revision_span = {"start": 0, "end": 1, "quote": revision[0]}
                    if variant == "bad_span": source_span["quote"] = "!"
                    finding = {"category": category, "source_span": source_span, "revision_span": revision_span,
                               "rationale": "A controlled fixture reports a semantic difference.",
                               "evidence_refs": [{"kind": "bound_task_execution", "task_id": current_task["task_id"],
                                                  "task_ref": "codex-agent:quality-recheck-fixture"}]}
                    body["items"][0]["checks"][0]["findings"].append(finding)
                    return body
                result_path = self.model_result(root, task, transform_result=add_finding)
                request = self.model_import_request(root, manifest, status, task_stage, result_path, f"model-result-{variant}")

                response = self.invoke(["recheck", "--request", str(request)], 2 if variant == "finding" else 3)

                if variant == "bad_span":
                    self.assertEqual(response["code"], "model_result_span_invalid")
                else:
                    self.assertEqual(response["code"], "recheck_requires_review")
                    from workflow_contract import validate_workflow_stage
                    stage = validate_workflow_stage(Path(response["stage_manifest"]), expected_stage_type="quality_recheck", allow_controlled_test=True)
                    report_path = stage["output_paths"]["recheck-report.json"]
                    report = json.loads(report_path.read_text(encoding="utf-8"))
                    self.assertEqual(report["status"], "new_defect")
                    self.assertFalse(report["resolution_eligible"])
                    scope = json.loads(stage["output_paths"]["required-human-review.json"].read_text(encoding="utf-8"))
                    evidence = root / "attempted-review.txt"
                    evidence.write_text("test-only attempted acceptance", encoding="utf-8")
                    revision = report["accepted_revision"]
                    revision_hashes = {row["item_id"]: row["sha256"] for row in revision["item_content_sha256"]}
                    category_map = {row["item_id"]: row["required_categories"] for row in scope["required_categories_by_item"]}
                    reviewers = [{"item_id": item_id, "review_categories": category_map[item_id], "verdict": "accepted",
                                  "reviewer": "synthetic-reviewer", "reviewed_at": "2026-10-23T00:04:00Z",
                                  "evidence": {"path": str(evidence), "sha256": hash_file(evidence)}, "evidence_kind": "test_only",
                                  "revision_content_sha256": revision_hashes[item_id], "recheck_report_sha256": hash_file(report_path)}
                                 for item_id in scope["required_item_ids"]]
                    resume = root / "resume-after-finding.json"
                    pause_refs = [{"event_id": event_id, "event_sha256": event["event_sha256"]}
                                  for event_id in status["pause_event_ids"]
                                  for event in status["events"] if event["event_id"] == event_id]
                    resume.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest), "stage_kind": "source",
                        "stage_id": "resume-after-finding", "recheck_stage_manifest_path": response["stage_manifest"],
                        "pause_event_refs": pause_refs, "accepted_revision": {key: revision[key] for key in ("kind", "manifest_path", "manifest_sha256", "candidates_sha256", "content_sha256")},
                        "reviewer_events": reviewers, "allow_controlled_test": True}), encoding="utf-8")
                    rejected = self.invoke(["resume", "--request", str(resume)], 2)
                    self.assertEqual(rejected["code"], "resume_recheck_unresolved")

    def test_model_import_rejects_new_pause_and_resigned_stale_task(self):
        import hashlib
        from job_contract import canonical_json, hash_file
        from workflow_contract import workflow_stage_sha256
        for variant in ("new_pause", "resigned_task"):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
                root = Path(td)
                manifest, status, task_stage, task = self.model_task_fixture(root)
                result_path = self.model_result(root, task)
                if variant == "new_pause":
                    event_payload = json.loads((root / "quality-record.json").read_text(encoding="utf-8"))
                    event_payload["event_id"] = "event-after-model-export"
                    event_payload["defect_type"] = "number"
                    new_event_request = root / "new-pause.json"
                    new_event_request.write_text(json.dumps(event_payload), encoding="utf-8")
                    self.assertEqual(self.invoke(["record", "--request", str(new_event_request)], 0)["code"], "recorded")
                    status = self.invoke(["status", "--request", str(root / "quality-status.json")], 0)
                    expected_code = "model_task_stale"
                else:
                    model_task_path = task_stage.parent / "recheck-model-task.json"
                    altered_task = json.loads(model_task_path.read_text(encoding="utf-8"))
                    altered_task["context"]["rules_sha256"] = "0" * 64
                    altered_task["input_sha256"] = hashlib.sha256(canonical_json(altered_task["context"])).hexdigest()
                    altered_task["request_sha256"] = hashlib.sha256(canonical_json({key: value for key, value in altered_task.items() if key != "request_sha256"})).hexdigest()
                    model_task_path.write_bytes(canonical_json(altered_task))
                    stage_path = task_stage
                    record = json.loads(stage_path.read_text(encoding="utf-8"))
                    for output in record["outputs"]:
                        if output["path"] == "recheck-model-task.json":
                            output["sha256"] = hash_file(model_task_path)
                    record["manifest_sha256"] = workflow_stage_sha256(record)
                    stage_path.write_bytes(canonical_json(record))
                    expected_code = "model_task_stale"
                request = self.model_import_request(root, manifest, status, task_stage, result_path, f"model-import-{variant}")

                rejected = self.invoke(["recheck", "--request", str(request)], 3)

                self.assertEqual(rejected["code"], expected_code)

    def test_model_import_rejects_result_with_resigned_wrong_task_signature(self):
        import json
        from job_contract import canonical_json
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            manifest, status, task_stage, task = self.model_task_fixture(root)
            result_path = self.model_result(root, task)
            result_doc = json.loads(result_path.read_text(encoding="utf-8"))
            result_doc["request_sha256"] = "f" * 64
            result_path.write_bytes(canonical_json(result_doc))
            request = self.model_import_request(root, manifest, status, task_stage, result_path, "model-result-resigned")

            rejected = self.invoke(["recheck", "--request", str(request)], 3)

            self.assertEqual(rejected["code"], "result_task_mismatch")

    def test_model_import_rejects_resigned_task_that_changes_bound_export_identity(self):
        import hashlib
        from job_contract import canonical_json, hash_file, load_json
        from workflow_contract import validate_workflow_stage, workflow_stage_sha256
        with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
            root=Path(td)
            manifest,status,task_stage,task=self.model_task_fixture(root)
            stage=validate_workflow_stage(task_stage,expected_stage_type="quality_recheck",allow_controlled_test=True)
            export_request=next(item for item in stage["manifest"]["inputs"] if item["role"]=="recheck_request")
            original_request=load_json(Path(export_request["path"]))
            self.assertEqual(original_request["expected_model_producer"]["model"],"fixture-model")
            task_path=stage["output_paths"]["recheck-model-task.json"]
            task["task_id"]="attacker-resigned-task"
            task["expected_producer"]={"model":"attacker-model","effort":"high","role":"quality_reviewer"}
            task["request_sha256"]=hashlib.sha256(canonical_json({key:value for key,value in task.items() if key!="request_sha256"})).hexdigest()
            task_path.write_bytes(canonical_json(task))
            stage_record=load_json(task_stage)
            for output in stage_record["outputs"]:
                if output["path"]=="recheck-model-task.json": output["sha256"]=hash_file(task_path)
            stage_record["manifest_sha256"]=workflow_stage_sha256(stage_record)
            task_stage.write_bytes(canonical_json(stage_record))
            result_path=self.model_result(root,task)
            import_request=self.model_import_request(root,manifest,status,task_stage,result_path,"reject-resigned-export-identity")

            response=self.invoke(["recheck","--request",str(import_request)],3)

            self.assertEqual(response["code"],"model_task_stale")

    def test_combined_number_and_unit_recheck_aggregates_every_category(self):
        import hashlib
        from job_contract import canonical_json
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            helper = qc_fixtures.QualityControlCliTests()
            manifest, record_request, _, _, _ = helper.event_fixture(root, stage_kind="translation", defect="number")
            self.invoke(["record", "--request", str(record_request)], 0)
            second_event = json.loads(record_request.read_text(encoding="utf-8"))
            second_event["event_id"] = "event-unit-after-number"
            second_event["defect_type"] = "unit"
            second_request = root / "record-unit.json"
            second_request.write_text(json.dumps(second_event), encoding="utf-8")
            self.assertEqual(self.invoke(["record", "--request", str(second_request)], 0)["code"], "recorded")
            status = self.invoke(["status", "--request", str(root / "quality-status.json")], 0)
            from draft_articles import load_articles_stage
            article = load_articles_stage(Path(status["events"][0]["target_stage_manifest_path"]), allow_controlled_test=True, quality_purpose="diagnostic_recheck")
            identity = json.loads(Path(manifest).read_text(encoding="utf-8"))
            evidence = root / "unit-revision-evidence.txt"
            evidence.write_text("controlled unit-only revision", encoding="utf-8")
            blocks = []
            for block in article["blocks"]:
                original = article["translations"][block["block_id"]]["translation"]
                changed = original.replace("bar", "psi")
                self.assertNotEqual(changed, original)
                blocks.append({"block_id": block["block_id"],
                    "source_block_sha256": hashlib.sha256(canonical_json({"block_id": block["block_id"], "original_text": block["original_text"], "source": block["source"]})).hexdigest(),
                    "translation": changed, "translation_sha256": hashlib.sha256(changed.encode("utf-8")).hexdigest()})
            revision = root / "unit-only-translation-revision.json"
            revision.write_text(json.dumps({"schema_version":"1.0", "job_id":identity["job_id"], "input_identity":identity["input_identity"],
                "standard_id":identity["standard_id"], "edition":identity["edition"], "source_sha256":identity["source_sha256"],
                "stage_kind":"translation", "input_kind":"synthetic", "execution_kind":"controlled_test", "evidence_kind":"test_only",
                "test_only":True, "actor":"synthetic-test-actor", "occurred_at":"2026-10-23T00:05:00Z",
                "evidence":{"path":str(evidence),"sha256":hashlib.sha256(evidence.read_bytes()).hexdigest()}, "blocks":blocks}), encoding="utf-8")
            request = root / "combined-number-unit-recheck.json"
            request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest), "stage_id":"combined-number-unit-recheck",
                "stage_kind":"translation", "pause_event_ids":status["pause_event_ids"], "revision_candidate_path":str(revision),
                "allow_controlled_test":True}), encoding="utf-8")

            response = self.invoke(["recheck", "--request", str(request)], 2)

            self.assertEqual(response["code"], "recheck_requires_review")
            from workflow_contract import validate_workflow_stage
            stage = validate_workflow_stage(Path(response["stage_manifest"]), expected_stage_type="quality_recheck", allow_controlled_test=True)
            report = json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "new_defect")
            self.assertFalse(report["resolution_eligible"])
            for item in report["items"]:
                checks = {check["rule"]: check["status"] for check in item["checks"]}
                self.assertEqual(checks["numbers"], "clear")
                self.assertEqual(checks["units"], "defect")
                self.assertEqual(item["status"], "defect")

    def test_recheck_commits_full_population_and_itemized_review_scope(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            helper = qc_fixtures.QualityControlCliTests()
            manifest, record_request, _, _, _ = helper.event_fixture(root, population_count=12)
            self.invoke(["record", "--request", str(record_request)], 0)
            status = self.invoke(["status", "--request", str(root / "quality-status.json")], 0)
            request = root / "quality-recheck.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "recheck-001", "stage_kind": "source",
                "pause_event_ids": status["pause_event_ids"],
                "allow_controlled_test": True,
            }), encoding="utf-8")

            result = self.invoke(["recheck", "--request", str(request)], 2)

            self.assertEqual(result["code"], "recheck_requires_review")
            self.assertEqual({Path(item).name for item in result["output_files"]}, {
                "recheck-report.json", "required-human-review.json", "rules-manifest.json",
            })
            stage_path = manifest.parent / "workflow-stages" / "recheck-001" / "stage-manifest.json"
            from workflow_contract import validate_workflow_stage
            stage = validate_workflow_stage(stage_path, expected_stage_type="quality_recheck", allow_controlled_test=True)
            report = json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            review = json.loads(stage["output_paths"]["required-human-review.json"].read_text(encoding="utf-8"))
            plan = json.loads((Path(status["events"][0]["sampling_stage_manifest_path"]).parent / "sampling-plan.json").read_text(encoding="utf-8"))
            complete_population_ids = [row["item_id"] for row in plan["population"]]
            self.assertGreater(len(complete_population_ids), len(plan["union_ids"]))
            self.assertEqual(report["population_ids"], complete_population_ids)
            self.assertEqual([item["item_id"] for item in report["items"]], complete_population_ids)
            self.assertTrue(all(item["checks"] and item["checks"][0]["rule"] == "numbers"
                                and item["checks"][0]["status"] in {"clear", "defect"}
                                for item in report["items"]))
            self.assertEqual(review["required_item_ids"], complete_population_ids)
            self.assertEqual(review["scope"], "full_population")

    def test_translation_number_recheck_runs_same_class_rule_for_every_block(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            helper = qc_fixtures.QualityControlCliTests()
            manifest, record_request, _, _, _ = helper.event_fixture(root, stage_kind="translation", defect="number")
            self.invoke(["record", "--request", str(record_request)], 0)
            status_request = root / "quality-status.json"
            status = self.invoke(["status", "--request", str(status_request)], 0)
            request = root / "quality-recheck.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "recheck-translation", "stage_kind": "translation",
                "pause_event_ids": status["pause_event_ids"], "allow_controlled_test": True,
            }), encoding="utf-8")

            self.invoke(["recheck", "--request", str(request)], 2)

            stage_path = manifest.parent / "workflow-stages" / "recheck-translation" / "stage-manifest.json"
            from workflow_contract import validate_workflow_stage
            stage = validate_workflow_stage(stage_path, expected_stage_type="quality_recheck", allow_controlled_test=True)
            report = json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            self.assertEqual(len(report["items"]), len(report["population_ids"]))
            self.assertEqual([item["item_id"] for item in report["items"]], report["population_ids"])
            self.assertTrue(all(item["checks"] for item in report["items"]))
            self.assertTrue(all(check["rule"] == "numbers" and check["status"] in {"clear", "defect"}
                                for item in report["items"] for check in item["checks"]))
            self.assertTrue(report["resolution_eligible"])

    def test_resume_rejects_a_recheck_without_itemized_human_review(self):
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            helper = qc_fixtures.QualityControlCliTests()
            manifest, record_request, _, _, _ = helper.event_fixture(root, defect="unknown")
            self.invoke(["record", "--request", str(record_request)], 0)
            status = self.invoke(["status", "--request", str(root / "quality-status.json")], 0)
            recheck_request = root / "quality-recheck.json"
            recheck_request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "review-needed",
                "stage_kind": "source", "pause_event_ids": status["pause_event_ids"],
                "allow_controlled_test": True,
            }), encoding="utf-8")
            self.invoke(["recheck", "--request", str(recheck_request)], 2)
            recheck_manifest = manifest.parent / "workflow-stages" / "review-needed" / "stage-manifest.json"
            event = status["events"][0]
            import hashlib
            from job_contract import hash_file
            target_manifest=Path(event["target_stage_manifest_path"])
            from source_contract import validate_stage
            target_stage=validate_stage(target_manifest)
            review_scope=json.loads((manifest.parent/"workflow-stages"/"review-needed"/"required-human-review.json").read_text(encoding="utf-8"))
            review_evidence=root/"partial-review.txt"; review_evidence.write_text("source category only",encoding="utf-8")
            reviewer_events=[{"item_id":item_id,"review_categories":["source_review"],"verdict":"accepted","reviewer":"synthetic-reviewer","reviewed_at":"2026-10-23T00:02:00Z","evidence":{"path":str(review_evidence),"sha256":hash_file(review_evidence)},"evidence_kind":"test_only","revision_content_sha256":hashlib.sha256(b"test-only-invalid-binding").hexdigest(),"recheck_report_sha256":hash_file(manifest.parent/"workflow-stages"/"review-needed"/"recheck-report.json")} for item_id in review_scope["required_item_ids"]]
            resume_request = root / "quality-resume.json"
            resume_request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(manifest), "stage_kind": "source",
                "stage_id": "resume-missing-review", "recheck_stage_manifest_path": str(recheck_manifest),
                "pause_event_refs": [{"event_id": event["event_id"], "event_sha256": event["event_sha256"]}],
                "accepted_revision": {"kind": "source_candidate", "manifest_path": str(target_manifest), "manifest_sha256":hash_file(target_manifest), "candidates_sha256":hash_file(target_stage["output_paths"]["candidates.json"]), "content_sha256":hashlib.sha256(b"test-only-invalid-binding").hexdigest()},
                "reviewer_events": reviewer_events, "allow_controlled_test": True,
            }), encoding="utf-8")

            result = self.invoke(["resume", "--request", str(resume_request)], 2)

            self.assertEqual(result["code"], "human_review_incomplete")
            self.assertEqual(result["output_files"], [])

    def test_source_resume_accepts_only_reviewed_candidate_for_normal_advance(self):
        import hashlib, subprocess
        from job_contract import hash_file
        from tests.test_source_review_cli import SourceReviewCliTests
        with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
            root=Path(td); helper=qc_fixtures.QualityControlCliTests()
            manifest,record_request,_,_,_=helper.event_fixture(root,stage_kind="source",defect="number")
            self.invoke(["record","--request",str(record_request)],0)
            status=self.invoke(["status","--request",str(root/"quality-status.json")],0)
            original_event=status["events"][0]
            revision_request=root/"source-revision.json"
            revision_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"text-revision","source_lang":"en","input_kind":"synthetic"}),encoding="utf-8")
            produced=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"source_text.py"),"--request",str(revision_request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
            self.assertEqual(produced.returncode,0,produced.stdout+produced.stderr)
            candidate=manifest.parent/"source-stages"/"text-revision"/"stage-manifest.json"
            candidates=json.loads((candidate.parent/"candidates.json").read_text(encoding="utf-8"))
            risk={"schema_version":"1.0","source_sha256":candidates["source"]["sha256"],"blocks":[{"block_id":block["block_id"],"risk_tier":"ordinary","rationale":"test-only fixture"} for block in candidates["blocks"]]}
            revision_review_root=root/"revision-review-fixture"; revision_review_root.mkdir()
            _,review_dir=SourceReviewCliTests().run_review(revision_review_root,"review-revision",manifest,candidate,candidates,risk_map=risk)
            review_manifest=review_dir/"stage-manifest.json"
            recheck_request=root/"source-recheck.json"
            recheck_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"source-recheck","stage_kind":"source","pause_event_ids":status["pause_event_ids"],"revision_candidate_path":str(candidate),"allow_controlled_test":True}),encoding="utf-8")
            recheck_result=self.invoke(["recheck","--request",str(recheck_request)],2)
            recheck_manifest=manifest.parent/"workflow-stages"/"source-recheck"/"stage-manifest.json"
            self.assertEqual(recheck_result["code"],"recheck_requires_review",json.dumps(recheck_result,ensure_ascii=False))
            self.assertEqual(Path(recheck_result["stage_manifest"]),recheck_manifest)
            unauthorized_recheck=json.loads(recheck_request.read_text(encoding="utf-8"))
            unauthorized_recheck.update({"stage_id":"source-recheck-without-test-authorization","allow_controlled_test":False})
            unauthorized_recheck_path=root/"source-recheck-without-test-authorization.json"
            unauthorized_recheck_path.write_text(json.dumps(unauthorized_recheck),encoding="utf-8")
            denied_recheck=self.invoke(["recheck","--request",str(unauthorized_recheck_path)],3)
            self.assertEqual(denied_recheck["code"],"controlled_test_forbidden")
            from workflow_contract import validate_workflow_stage
            stage=validate_workflow_stage(recheck_manifest,expected_stage_type="quality_recheck",allow_controlled_test=True)
            report=json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            scope=json.loads(stage["output_paths"]["required-human-review.json"].read_text(encoding="utf-8"))
            review_evidence=root/"source-review-evidence.txt"; review_evidence.write_text("controlled full-page review",encoding="utf-8")
            accepted_hash={item["item_id"]:item["sha256"] for item in report["accepted_revision"]["item_content_sha256"]}
            required_categories={item["item_id"]:item["required_categories"] for item in scope["required_categories_by_item"]}
            reviewers=[{"item_id":item_id,"review_categories":required_categories[item_id],"verdict":"accepted","reviewer":"synthetic-source-reviewer","reviewed_at":"2026-10-23T00:03:00Z","evidence":{"path":str(review_evidence),"sha256":hash_file(review_evidence)},"evidence_kind":"test_only","revision_content_sha256":accepted_hash[item_id],"recheck_report_sha256":hash_file(stage["output_paths"]["recheck-report.json"])} for item_id in scope["required_item_ids"]]
            resume=root/"resume-source.json"
            accepted=report["accepted_revision"]
            resume.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"source","stage_id":"source-resume","recheck_stage_manifest_path":str(recheck_manifest),"pause_event_refs":[{"event_id":original_event["event_id"],"event_sha256":original_event["event_sha256"]}],"accepted_revision":{"kind":"source_candidate","manifest_path":accepted["manifest_path"],"manifest_sha256":accepted["manifest_sha256"],"candidates_sha256":accepted["candidates_sha256"],"content_sha256":accepted["content_sha256"]},"reviewer_events":reviewers,"allow_controlled_test":True}),encoding="utf-8")
            no_authorization=json.loads(resume.read_text(encoding="utf-8"))
            no_authorization.update({"stage_id":"source-resume-without-test-authorization","allow_controlled_test":False})
            no_authorization_request=root/"resume-source-without-test-authorization.json"
            no_authorization_request.write_text(json.dumps(no_authorization),encoding="utf-8")
            denied=self.invoke(["resume","--request",str(no_authorization_request)],3)
            self.assertEqual(denied["code"],"controlled_test_forbidden")
            pause_epoch=status["quality_epoch"]
            resumed=self.invoke(["resume","--request",str(resume)],0)
            self.assertEqual(resumed["code"],"resumed")
            self.assertNotEqual(resumed["quality_epoch"],pause_epoch)
            old_advance=root/"old-source-advance.json"
            original_candidate=Path(original_event["target_stage_manifest_path"])
            old_review=manifest.parent/"source-stages"/"review-sampling"/"stage-manifest.json"
            old_advance.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"advance-old-candidate","candidate_stage_manifest_path":str(original_candidate),"review_stage_manifest_path":str(old_review),"allow_controlled_test":True}),encoding="utf-8")
            old_result=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"source_advance.py"),"advance","--request",str(old_advance)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
            self.assertEqual(old_result.returncode,2,old_result.stdout+old_result.stderr)
            self.assertEqual(json.loads(old_result.stdout)["code"],"accepted_revision_mismatch")
            new_advance=root/"new-source-advance.json"
            new_advance.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"advance-accepted-candidate","candidate_stage_manifest_path":str(candidate),"review_stage_manifest_path":str(review_manifest),"allow_controlled_test":True}),encoding="utf-8")
            advanced=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"source_advance.py"),"advance","--request",str(new_advance)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
            self.assertNotEqual(json.loads(advanced.stdout)["code"],"accepted_revision_mismatch",advanced.stdout+advanced.stderr)

    def test_rule_code_change_preserves_old_resolution_as_stale_and_reopens_pause(self):
        import hashlib, subprocess
        from job_contract import hash_file
        from tests.test_source_review_cli import SourceReviewCliTests
        with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
            root=Path(td); helper=qc_fixtures.QualityControlCliTests()
            manifest,record_request,_,_,_=helper.event_fixture(root,stage_kind="source",defect="number")
            self.invoke(["record","--request",str(record_request)],0)
            status=self.invoke(["status","--request",str(root/"quality-status.json")],0)
            original_event=status["events"][0]
            revision_request=root/"source-revision.json"
            revision_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"text-revision","source_lang":"en","input_kind":"synthetic"}),encoding="utf-8")
            produced=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"source_text.py"),"--request",str(revision_request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
            self.assertEqual(produced.returncode,0,produced.stdout+produced.stderr)
            candidate=manifest.parent/"source-stages"/"text-revision"/"stage-manifest.json"
            candidates=json.loads((candidate.parent/"candidates.json").read_text(encoding="utf-8"))
            risk={"schema_version":"1.0","source_sha256":candidates["source"]["sha256"],"blocks":[{"block_id":block["block_id"],"risk_tier":"ordinary","rationale":"test-only fixture"} for block in candidates["blocks"]]}
            review_root=root/"revision-review-fixture"; review_root.mkdir()
            _,review_dir=SourceReviewCliTests().run_review(review_root,"review-revision",manifest,candidate,candidates,risk_map=risk)
            recheck_request=root/"source-recheck.json"
            recheck_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"source-recheck","stage_kind":"source","pause_event_ids":status["pause_event_ids"],"revision_candidate_path":str(candidate),"allow_controlled_test":True}),encoding="utf-8")
            self.assertEqual(self.invoke(["recheck","--request",str(recheck_request)],2)["code"],"recheck_requires_review")
            recheck_manifest=manifest.parent/"workflow-stages"/"source-recheck"/"stage-manifest.json"
            from workflow_contract import validate_workflow_stage
            stage=validate_workflow_stage(recheck_manifest,expected_stage_type="quality_recheck",allow_controlled_test=True)
            report=json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            scope=json.loads(stage["output_paths"]["required-human-review.json"].read_text(encoding="utf-8"))
            evidence=root/"source-review-evidence.txt"; evidence.write_text("controlled full-page review",encoding="utf-8")
            accepted_hash={item["item_id"]:item["sha256"] for item in report["accepted_revision"]["item_content_sha256"]}
            categories={item["item_id"]:item["required_categories"] for item in scope["required_categories_by_item"]}
            reviewers=[{"item_id":item_id,"review_categories":categories[item_id],"verdict":"accepted","reviewer":"synthetic-source-reviewer","reviewed_at":"2026-10-23T00:03:00Z","evidence":{"path":str(evidence),"sha256":hash_file(evidence)},"evidence_kind":"test_only","revision_content_sha256":accepted_hash[item_id],"recheck_report_sha256":hash_file(stage["output_paths"]["recheck-report.json"])} for item_id in scope["required_item_ids"]]
            accepted=report["accepted_revision"]
            resume=root/"resume-source.json"
            resume.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"source","stage_id":"source-resume","recheck_stage_manifest_path":str(recheck_manifest),"pause_event_refs":[{"event_id":original_event["event_id"],"event_sha256":original_event["event_sha256"]}],"accepted_revision":{"kind":"source_candidate","manifest_path":accepted["manifest_path"],"manifest_sha256":accepted["manifest_sha256"],"candidates_sha256":accepted["candidates_sha256"],"content_sha256":accepted["content_sha256"]},"reviewer_events":reviewers,"allow_controlled_test":True}),encoding="utf-8")
            pause_epoch=status["quality_epoch"]
            resumed=self.invoke(["resume","--request",str(resume)],0)
            self.assertEqual(resumed["code"],"resumed")
            qc_path=ROOT/"scripts"/"quality_control.py"
            original_bytes=qc_path.read_bytes()
            try:
                qc_path.write_bytes(original_bytes+b"\n# controlled test-only simulated rule version change\n")
                changed_request=root/"status-after-rule-change.json"
                changed_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"source"}),encoding="utf-8")
                changed=self.invoke(["status","--request",str(changed_request)],0)
                self.assertNotEqual(changed["code"],"control_chain_invalid",changed)
                self.assertTrue(changed.get("paused"),changed)
                self.assertTrue(changed.get("stale_resolutions"),changed)
                self.assertNotEqual(changed["quality_epoch"],pause_epoch)
                self.assertNotEqual(changed["quality_epoch"],resumed["quality_epoch"])
                replay=self.invoke(["resume","--request",str(resume)],0)
                self.assertEqual(replay["code"],"idempotent_resume")
                self.assertTrue(replay["paused"])
                fresh=root/"fresh-recheck-request.json"
                fresh.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"fresh-after-rule-change","stage_kind":"source","pause_event_ids":changed["pause_event_ids"],"revision_candidate_path":str(candidate),"allow_controlled_test":True}),encoding="utf-8")
                self.assertEqual(self.invoke(["recheck","--request",str(fresh)],2)["code"],"recheck_requires_review")
            finally:
                qc_path.write_bytes(original_bytes)

    def test_latest_stale_resolution_supersedes_older_matching_rules(self):
        import subprocess
        from job_contract import hash_file
        from tests.test_source_review_cli import SourceReviewCliTests
        with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
            root=Path(td); helper=qc_fixtures.QualityControlCliTests()
            manifest,record_request,_,_,_=helper.event_fixture(root,stage_kind="source",defect="number")
            self.invoke(["record","--request",str(record_request)],0)
            revision_request=root/"source-revision.json"
            revision_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"text-revision","source_lang":"en","input_kind":"synthetic"}),encoding="utf-8")
            produced=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"source_text.py"),"--request",str(revision_request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
            self.assertEqual(produced.returncode,0,produced.stdout+produced.stderr)
            candidate=manifest.parent/"source-stages"/"text-revision"/"stage-manifest.json"
            candidates=json.loads((candidate.parent/"candidates.json").read_text(encoding="utf-8"))
            risk={"schema_version":"1.0","source_sha256":candidates["source"]["sha256"],"blocks":[{"block_id":block["block_id"],"risk_tier":"ordinary","rationale":"test-only fixture"} for block in candidates["blocks"]]}
            review_root=root/"revision-review-fixture"; review_root.mkdir()
            _,review_dir=SourceReviewCliTests().run_review(review_root,"review-revision",manifest,candidate,candidates,risk_map=risk)
            qc_path=ROOT/"scripts"/"quality_control.py"
            original_bytes=qc_path.read_bytes()

            def resume_with_current_rules(stage_id:str,resume_id:str):
                status_request=root/f"{stage_id}-status.json"
                status_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"source"}),encoding="utf-8")
                status=self.invoke(["status","--request",str(status_request)],0)
                self.assertTrue(status["paused"],status)
                recheck_request=root/f"{stage_id}-request.json"
                recheck_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":stage_id,"stage_kind":"source","pause_event_ids":status["pause_event_ids"],"revision_candidate_path":str(candidate),"allow_controlled_test":True}),encoding="utf-8")
                self.assertEqual(self.invoke(["recheck","--request",str(recheck_request)],2)["code"],"recheck_requires_review")
                recheck_manifest=manifest.parent/"workflow-stages"/stage_id/"stage-manifest.json"
                from workflow_contract import validate_workflow_stage
                stage=validate_workflow_stage(recheck_manifest,expected_stage_type="quality_recheck",allow_controlled_test=True)
                report=json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
                scope=json.loads(stage["output_paths"]["required-human-review.json"].read_text(encoding="utf-8"))
                evidence=root/f"{stage_id}-human-review.txt"; evidence.write_text("synthetic test-only full review",encoding="utf-8")
                accepted_hash={item["item_id"]:item["sha256"] for item in report["accepted_revision"]["item_content_sha256"]}
                categories={item["item_id"]:item["required_categories"] for item in scope["required_categories_by_item"]}
                reviewers=[{"item_id":item_id,"review_categories":categories[item_id],"verdict":"accepted","reviewer":"synthetic-source-reviewer","reviewed_at":"2026-10-23T00:03:00Z","evidence":{"path":str(evidence),"sha256":hash_file(evidence)},"evidence_kind":"test_only","revision_content_sha256":accepted_hash[item_id],"recheck_report_sha256":hash_file(stage["output_paths"]["recheck-report.json"])} for item_id in scope["required_item_ids"]]
                accepted=report["accepted_revision"]
                resume_request=root/f"{resume_id}-request.json"
                resume_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"source","stage_id":resume_id,"recheck_stage_manifest_path":str(recheck_manifest),"pause_event_refs":[{"event_id":event["event_id"],"event_sha256":event["event_sha256"]} for event in status["events"] if event.get("event_kind")!="resolution" and event["event_id"] in status["pause_event_ids"]],"accepted_revision":{"kind":"source_candidate","manifest_path":accepted["manifest_path"],"manifest_sha256":accepted["manifest_sha256"],"candidates_sha256":accepted["candidates_sha256"],"content_sha256":accepted["content_sha256"]},"reviewer_events":reviewers,"allow_controlled_test":True}),encoding="utf-8")
                resumed=self.invoke(["resume","--request",str(resume_request)],0)
                self.assertEqual(resumed["code"],"resumed")
                return resume_request

            try:
                resume_with_current_rules("recheck-a1","resume-a1")
                qc_path.write_bytes(original_bytes+b"\n# controlled test-only rule version B\n")
                p=root/"status-b1.json"; p.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"source"}),encoding="utf-8")
                changed=self.invoke(["status","--request",str(p)],0)
                self.assertTrue(changed["paused"],changed)
                self.assertEqual(changed["stale_resolutions"],["resume-a1"])
                resume_with_current_rules("recheck-b2","resume-b2")
                b_status=root/"status-b-after-resume.json"; b_status.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"source"}),encoding="utf-8")
                self.assertFalse(self.invoke(["status","--request",str(b_status)],0)["paused"])
                qc_path.write_bytes(original_bytes)
                a_status=root/"status-a-after-b.json"; a_status.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"source"}),encoding="utf-8")
                returned=self.invoke(["status","--request",str(a_status)],0)
                self.assertTrue(returned["paused"],returned)
                self.assertEqual(returned["stale_resolutions"],["resume-b2"])
                resume_with_current_rules("recheck-a3","resume-a3")
                final_status=root/"status-a-final.json"; final_status.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"source"}),encoding="utf-8")
                self.assertFalse(self.invoke(["status","--request",str(final_status)],0)["paused"])
            finally:
                qc_path.write_bytes(original_bytes)

    def test_recheck_binds_full_translation_revision_to_original_block_identity(self):
        import hashlib
        from job_contract import canonical_json
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            helper = qc_fixtures.QualityControlCliTests()
            manifest, record_request, _, _, _ = helper.event_fixture(root, stage_kind="translation", defect="number")
            self.invoke(["record", "--request", str(record_request)], 0)
            status = self.invoke(["status", "--request", str(root / "quality-status.json")], 0)
            event = status["events"][0]
            from draft_articles import load_articles_stage
            article = load_articles_stage(Path(event["target_stage_manifest_path"]), allow_controlled_test=True, quality_purpose="diagnostic_recheck")
            identity = json.loads(Path(manifest).read_text(encoding="utf-8"))
            evidence = root / "revision-evidence.txt"
            evidence.write_text("controlled revision evidence", encoding="utf-8")
            revised = []
            for block in article["blocks"]:
                translation = article["translations"][block["block_id"]]["translation"] + " revised"
                revised.append({"block_id": block["block_id"],
                    "source_block_sha256": hashlib.sha256(canonical_json({"block_id": block["block_id"], "original_text": block["original_text"], "source": block["source"]})).hexdigest(),
                    "translation": translation,
                    "translation_sha256": hashlib.sha256(translation.encode("utf-8")).hexdigest()})
            revision = root / "translation-revision.json"
            revision.write_text(json.dumps({"schema_version":"1.0", "job_id":identity["job_id"],
                "input_identity":identity["input_identity"], "standard_id":identity["standard_id"],
                "edition":identity["edition"], "source_sha256":identity["source_sha256"],
                "stage_kind":"translation", "input_kind":"synthetic", "execution_kind":"controlled_test",
                "evidence_kind":"test_only", "test_only":True, "actor":"synthetic-test-actor",
                "occurred_at":"2026-10-23T00:00:00Z",
                "evidence":{"path":str(evidence),"sha256":hashlib.sha256(evidence.read_bytes()).hexdigest()},
                "blocks":revised}, ensure_ascii=False), encoding="utf-8")
            request = root / "quality-recheck.json"
            request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest),
                "stage_id":"recheck-revised", "stage_kind":"translation", "pause_event_ids":status["pause_event_ids"],
                "revision_candidate_path":str(revision), "allow_controlled_test":True}), encoding="utf-8")

            self.invoke(["recheck", "--request", str(request)], 2)

            stage_path = manifest.parent / "workflow-stages" / "recheck-revised" / "stage-manifest.json"
            from workflow_contract import validate_workflow_stage
            stage = validate_workflow_stage(stage_path, expected_stage_type="quality_recheck", allow_controlled_test=True)
            report = json.loads(stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            self.assertEqual(report["accepted_revision"]["kind"], "translation_candidate")
            self.assertEqual(len(report["accepted_revision"]["item_content_sha256"]), len(report["population_ids"]))
            self.assertTrue(report["accepted_revision"]["test_only"])

    def test_complete_itemized_test_review_appends_resolution_and_changes_epoch(self):
        import hashlib
        from job_contract import canonical_json, hash_file
        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as td:
            root = Path(td)
            helper = qc_fixtures.QualityControlCliTests()
            manifest, record_request, _, _, _ = helper.event_fixture(root, stage_kind="translation", defect="number")
            self.invoke(["record", "--request", str(record_request)], 0)
            status_request = root / "quality-status.json"
            before = self.invoke(["status", "--request", str(status_request)], 0)
            event = before["events"][0]
            from draft_articles import load_articles_stage
            article = load_articles_stage(Path(event["target_stage_manifest_path"]), allow_controlled_test=True, quality_purpose="diagnostic_recheck")
            identity = json.loads(Path(manifest).read_text(encoding="utf-8"))
            revision_evidence = root / "revision-evidence.txt"; revision_evidence.write_text("controlled revision", encoding="utf-8")
            revision_blocks = []
            for block in article["blocks"]:
                text = article["translations"][block["block_id"]]["translation"] + " corrected"
                revision_blocks.append({"block_id":block["block_id"], "source_block_sha256":hashlib.sha256(canonical_json({"block_id":block["block_id"],"original_text":block["original_text"],"source":block["source"]})).hexdigest(), "translation":text, "translation_sha256":hashlib.sha256(text.encode("utf-8")).hexdigest()})
            revision_path = root / "translation-revision.json"
            revision_path.write_text(json.dumps({"schema_version":"1.0", "job_id":identity["job_id"], "input_identity":identity["input_identity"], "standard_id":identity["standard_id"], "edition":identity["edition"], "source_sha256":identity["source_sha256"], "stage_kind":"translation", "input_kind":"synthetic", "execution_kind":"controlled_test", "evidence_kind":"test_only", "test_only":True, "actor":"synthetic-test-actor", "occurred_at":"2026-10-23T00:00:00Z", "evidence":{"path":str(revision_evidence),"sha256":hash_file(revision_evidence)}, "blocks":revision_blocks}), encoding="utf-8")
            recheck_request = root / "quality-recheck.json"
            recheck_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest), "stage_id":"complete-recheck", "stage_kind":"translation", "pause_event_ids":before["pause_event_ids"], "revision_candidate_path":str(revision_path), "allow_controlled_test":True}), encoding="utf-8")
            self.invoke(["recheck", "--request", str(recheck_request)], 2)
            recheck_manifest = manifest.parent / "workflow-stages" / "complete-recheck" / "stage-manifest.json"
            from workflow_contract import validate_workflow_stage
            recheck_stage = validate_workflow_stage(recheck_manifest, expected_stage_type="quality_recheck", allow_controlled_test=True)
            report_path = recheck_stage["output_paths"]["recheck-report.json"]
            report = json.loads(report_path.read_text(encoding="utf-8"))
            review_path = root / "review-evidence.txt"; review_path.write_text("controlled item reviews", encoding="utf-8")
            revision_item_hashes = {item["item_id"]:item["sha256"] for item in report["accepted_revision"]["item_content_sha256"]}
            review_scope=json.loads(recheck_stage["output_paths"]["required-human-review.json"].read_text(encoding="utf-8"))
            required_categories={row["item_id"]:row["required_categories"] for row in review_scope["required_categories_by_item"]}
            reviewer_events = [{"item_id":item_id, "review_categories":required_categories[item_id], "verdict":"accepted", "reviewer":"synthetic-test-reviewer", "reviewed_at":"2026-10-23T00:01:00Z", "evidence":{"path":str(review_path),"sha256":hash_file(review_path)}, "evidence_kind":"test_only", "revision_content_sha256":revision_item_hashes[item_id], "recheck_report_sha256":hash_file(report_path)} for item_id in review_scope["required_item_ids"]]
            resume_request = root / "quality-resume.json"
            resume_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest), "stage_kind":"translation", "stage_id":"resume-complete", "recheck_stage_manifest_path":str(recheck_manifest), "pause_event_refs":[{"event_id":event["event_id"],"event_sha256":event["event_sha256"]}], "accepted_revision":{"kind":"translation_candidate","path":report["accepted_revision"]["path"],"sha256":report["accepted_revision"]["sha256"],"content_sha256":report["accepted_revision"]["content_sha256"]}, "reviewer_events":reviewer_events, "allow_controlled_test":True}), encoding="utf-8")

            incomplete_request=root/"quality-resume-missing-category.json"
            incomplete_events=[]
            review_category_options=["source_review","translation_review","engineering_review","safety_review","reference_review"]
            for item in reviewer_events:
                retained=item["review_categories"][1:]
                extra=next(category for category in review_category_options if category not in item["review_categories"])
                incomplete_events.append(dict(item,review_categories=[*retained,extra]))
            incomplete_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest), "stage_kind":"translation", "stage_id":"resume-missing-category", "recheck_stage_manifest_path":str(recheck_manifest), "pause_event_refs":[{"event_id":event["event_id"],"event_sha256":event["event_sha256"]}], "accepted_revision":{"kind":"translation_candidate","path":report["accepted_revision"]["path"],"sha256":report["accepted_revision"]["sha256"],"content_sha256":report["accepted_revision"]["content_sha256"]}, "reviewer_events":incomplete_events, "allow_controlled_test":True}), encoding="utf-8")
            rejected=self.invoke(["resume", "--request", str(incomplete_request)], 2)
            self.assertEqual(rejected["code"],"human_review_incomplete")

            result = self.invoke(["resume", "--request", str(resume_request)], 0)

            self.assertEqual(result["code"], "resumed")
            replay = self.invoke(["resume", "--request", str(resume_request)], 0)
            self.assertEqual(replay["code"], "idempotent_resume")
            self.assertEqual(replay["event_sha256"], result["event_sha256"])
            after = self.invoke(["status", "--request", str(status_request)], 0)
            self.assertFalse(after["paused"])
            self.assertNotEqual(after["quality_epoch"], before["quality_epoch"])
            self.assertEqual(after["events"][-1]["event_kind"], "resolution")
            article_stage=manifest.parent/"workflow-stages"/"articles-001"/"stage-manifest.json"
            article_record=json.loads(article_stage.read_text(encoding="utf-8"))
            article_roles={item["role"]:Path(item["path"]) for item in article_record["inputs"]}
            old_translation=next(article_roles[key] for key in article_roles if key.startswith("translation_stage_manifest_"))
            from tests.test_draft_articles_cli import DraftArticlesCliTests
            draft_helper=DraftArticlesCliTests()
            candidate=article_roles["candidate_stage_manifest"]
            advance=article_roles["source_advance_manifest"]
            block_ids=[block["block_id"] for block in article["blocks"]]
            old_request=draft_helper.request(root,manifest,candidate,advance,block_ids,translations=[str(old_translation)])
            old_request_doc=json.loads(old_request.read_text(encoding="utf-8")); old_request_doc["stage_id"]="articles-old-after-resume"
            old_request.write_text(json.dumps(old_request_doc),encoding="utf-8")
            old_consumption,old_result=draft_helper.invoke(old_request,4)
            self.assertEqual(old_result["code"],"stale_task")
            accepted_doc=json.loads(Path(report["accepted_revision"]["path"]).read_text(encoding="utf-8"))
            from tests.workflow_fixtures import import_controlled_translation
            accepted_text=accepted_doc["blocks"][0]["translation"]
            fresh_translation=import_controlled_translation(root,manifest,candidate,advance,article["blocks"][0],accepted_text,suffix="after-resume")
            fresh_request=draft_helper.request(root,manifest,candidate,advance,block_ids,translations=[str(fresh_translation)])
            fresh_doc=json.loads(fresh_request.read_text(encoding="utf-8")); fresh_doc["stage_id"]="articles-accepted-after-resume"
            fresh_request.write_text(json.dumps(fresh_doc),encoding="utf-8")
            _,fresh_result=draft_helper.invoke(fresh_request,0)
            self.assertEqual(fresh_result["code"],"built")

            later_pause_request=root/"later-pause.json"
            later_pause=json.loads(record_request.read_text(encoding="utf-8"))
            later_pause["event_id"]="later-pause"
            later_pause["defect_type"]="unknown"
            later_pause_request.write_text(json.dumps(later_pause),encoding="utf-8")
            self.assertEqual(self.invoke(["record","--request",str(later_pause_request)],0)["code"],"recorded")
            replay_with_later_pause=self.invoke(["resume","--request",str(resume_request)],0)
            self.assertEqual(replay_with_later_pause["code"],"idempotent_resume")
            self.assertEqual(replay_with_later_pause["event_sha256"],result["event_sha256"])
            self.assertTrue(replay_with_later_pause["paused"])
            self.assertNotEqual(replay_with_later_pause["quality_epoch"],after["quality_epoch"])


if __name__ == "__main__":
    unittest.main()

