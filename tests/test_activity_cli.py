"""Public CLI contract tests for activity evidence and reduction reports."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import jsonschema

import test_job_preflight_cli as preflight_fixture


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "activity.py"


class ActivityCliTests(unittest.TestCase):
    def invoke(self, *arguments: str, expected: int = 0, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(CLI), *arguments], cwd=ROOT,
            capture_output=True, text=True, encoding="utf-8", check=False, env=env,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_records_activity_bound_to_a_registered_job(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = preflight_fixture.JobPreflightCliTests()
            _, jobs, request, _ = helper.prepare(root)
            helper.invoke("register", "--request", str(request))
            manifest = jobs / "JOB-001" / "manifest.json"
            event = {
                "schema_version": "1.0", "event_id": "event-1", "job_id": "JOB-001",
                "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "test-1",
                "stage": "review", "run_id": "run-1", "cold_run": True, "scope_id": "full",
                "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                "start": "2026-10-21T09:00:00+08:00", "end": "2026-10-21T09:30:00+08:00",
                "operation_count": 2, "evidence_kind": "actual",
            }
            event_path = root / "event.json"
            event_path.write_text(json.dumps(event), encoding="utf-8")

            result = self.invoke("record", "--manifest", str(manifest), "--event", str(event_path))

            response = json.loads(result.stdout)
            entries = (jobs / "JOB-001" / "activities.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(response["status"], "recorded")
            self.assertEqual(json.loads(entries[0]), event)
            self.assertEqual(len(entries), 1)

            repeated = self.invoke("record", "--manifest", str(manifest), "--event", str(event_path))

            self.assertEqual(json.loads(repeated.stdout)["status"], "duplicate")
            self.assertEqual(len((jobs / "JOB-001" / "activities.jsonl").read_text(encoding="utf-8").splitlines()), 1)

            event["event_id"] = "invalid-machine-event"
            event["category"] = "machine_wait"
            event["operation_count"] = 1
            event_path.write_text(json.dumps(event), encoding="utf-8")
            self.invoke("record", "--manifest", str(manifest), "--event", str(event_path), expected=3)
            self.assertEqual(len((jobs / "JOB-001" / "activities.jsonl").read_text(encoding="utf-8").splitlines()), 1)

    def test_incomplete_activity_log_blocks_further_appends(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = preflight_fixture.JobPreflightCliTests()
            _, jobs, request, _ = helper.prepare(root)
            helper.invoke("register", "--request", str(request))
            manifest = jobs / "JOB-001" / "manifest.json"
            log_path = jobs / "JOB-001" / "activities.jsonl"
            log_path.write_bytes(b'{"event_id":"interrupted"')
            event_path = root / "event.json"
            event_path.write_text(json.dumps({
                "schema_version": "1.0", "event_id": "valid", "job_id": "JOB-001",
                "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "test-1",
                "stage": "review", "run_id": "run-1", "cold_run": True, "scope_id": "full",
                "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                "start": "2026-10-21T09:00:00+08:00", "end": "2026-10-21T09:30:00+08:00",
                "operation_count": 2, "evidence_kind": "actual",
            }), encoding="utf-8")

            result = self.invoke("record", "--manifest", str(manifest), "--event", str(event_path), expected=4)

            self.assertEqual(json.loads(result.stdout)["code"], "corrupt_activity_log")
            self.assertEqual(log_path.read_bytes(), b'{"event_id":"interrupted"')

    def test_event_id_with_different_contents_is_a_non_overwriting_conflict(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = preflight_fixture.JobPreflightCliTests()
            _, jobs, request, _ = helper.prepare(root)
            helper.invoke("register", "--request", str(request))
            manifest = jobs / "JOB-001" / "manifest.json"
            event = {
                "schema_version": "1.0", "event_id": "event-conflict", "job_id": "JOB-001",
                "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "test-1",
                "stage": "review", "run_id": "run-1", "cold_run": True, "scope_id": "full",
                "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                "start": "2026-10-21T09:00:00+08:00", "end": "2026-10-21T09:30:00+08:00",
                "operation_count": 2, "evidence_kind": "actual",
            }
            event_path = root / "event.json"
            event_path.write_text(json.dumps(event), encoding="utf-8")
            self.invoke("record", "--manifest", str(manifest), "--event", str(event_path))
            event["operation_count"] = 3
            event_path.write_text(json.dumps(event), encoding="utf-8")

            result = self.invoke("record", "--manifest", str(manifest), "--event", str(event_path), expected=4)

            self.assertEqual(json.loads(result.stdout)["code"], "event_id_conflict")
            entries = (jobs / "JOB-001" / "activities.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(entries), 1)
            self.assertEqual(json.loads(entries[0])["operation_count"], 2)

    def test_report_uses_exact_seventy_percent_threshold_for_hours_and_operations(self) -> None:
        for candidate_microseconds, expected_met in ((273_300_000, True), (273_300_001, False)):
            with self.subTest(candidate_microseconds=candidate_microseconds), tempfile.TemporaryDirectory(dir=ROOT) as temporary:
                root = Path(temporary)
                helper = preflight_fixture.JobPreflightCliTests()
                _, jobs, request, _ = helper.prepare(root)
                helper.invoke("register", "--request", str(request))
                manifest = jobs / "JOB-001" / "manifest.json"
                descriptors = []
                for side, version, duration_microseconds, operations in (
                    ("baseline", "old", 911_000_000, 10),
                    ("candidate", "new", candidate_microseconds, 3),
                ):
                    run_id = f"{side}-boundary"
                    start = datetime(2026, 10, 21, 9, 0, tzinfo=timezone.utc)
                    end = start + timedelta(microseconds=duration_microseconds)
                    event = {
                        "schema_version": "1.0", "event_id": f"event-{run_id}", "job_id": "JOB-001",
                        "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": version,
                        "stage": "review", "run_id": run_id, "cold_run": True, "scope_id": "full",
                        "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                        "start": start.isoformat(), "end": end.isoformat(),
                        "operation_count": operations, "evidence_kind": "actual",
                    }
                    event_path = root / f"{run_id}.json"
                    event_path.write_text(json.dumps(event), encoding="utf-8")
                    self.invoke("record", "--manifest", str(manifest), "--event", str(event_path))
                    descriptors.append({
                        "manifest_path": str(manifest), "run_id": run_id, "software_version": version,
                        "scope_id": "full", "delivery_endpoint": "draft", "cold_run": True,
                        "evidence_kind": "actual", "completed": True,
                        "completion_evidence_ref": f"local:{run_id}",
                    })
                output = jobs / "JOB-001" / "threshold-report.json"
                report_request = root / "report-request.json"
                report_request.write_text(json.dumps({
                    "schema_version": "1.0", "baseline_runs": [descriptors[0]],
                    "candidate_runs": [descriptors[1]], "output_path": str(output),
                }), encoding="utf-8")

                self.invoke("report", "--request", str(report_request))

                report = json.loads(output.read_text(encoding="utf-8"))
                human_hours = report["metrics"]["human_hours"]
                operations_metric = report["metrics"]["operations"]
                self.assertAlmostEqual(report["baseline"]["human_hours"], 911 / 3600)
                self.assertAlmostEqual(report["candidate"]["human_hours"], candidate_microseconds / 3_600_000_000)
                self.assertEqual(human_hours["threshold_met"], expected_met)
                self.assertEqual(operations_metric["threshold_met"], True)
                self.assertEqual(operations_metric["reduction"], 0.7)
                self.assertEqual(human_hours["reduction"] >= 0.7, expected_met)

    def test_report_compares_actual_cold_runs_from_complete_descriptors(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = preflight_fixture.JobPreflightCliTests()
            _, jobs, request, _ = helper.prepare(root)
            helper.invoke("register", "--request", str(request))
            manifest = jobs / "JOB-001" / "manifest.json"
            descriptors = []
            for run_id, version, end, operations in (
                ("baseline-1", "old-1", "10:00:00", 4),
                ("candidate-1", "new-1", "09:30:00", 2),
            ):
                event = {
                    "schema_version": "1.0", "event_id": f"event-{run_id}", "job_id": "JOB-001",
                    "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": version,
                    "stage": "review", "run_id": run_id, "cold_run": True, "scope_id": "full",
                    "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                    "start": "2026-10-21T09:00:00+08:00", "end": f"2026-10-21T{end}+08:00",
                    "operation_count": operations, "evidence_kind": "actual",
                }
                event_path = root / f"{run_id}.event.json"
                event_path.write_text(json.dumps(event), encoding="utf-8")
                self.invoke("record", "--manifest", str(manifest), "--event", str(event_path))
                descriptors.append({
                    "manifest_path": str(manifest), "run_id": run_id, "software_version": version,
                    "scope_id": "full", "delivery_endpoint": "draft", "cold_run": True,
                    "evidence_kind": "actual", "completed": True,
                    "completion_evidence_ref": f"local-evidence:{run_id}",
                })
            for event_id, category, start, end, operations in (
                ("overlapping-review", "rework", "09:30:00", "10:30:00", 0),
                ("wait-cost", "machine_wait", "09:00:00", "09:40:00", 0),
                ("cache-cost", "cache_rerun", "09:00:00", "09:20:00", 2),
                ("prep-cost", "preparation", "08:55:00", "09:00:00", 1),
            ):
                event = {
                    "schema_version": "1.0", "event_id": event_id, "job_id": "JOB-001",
                    "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "old-1",
                    "stage": "review", "run_id": "baseline-1", "cold_run": True, "scope_id": "full",
                    "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": category,
                    "start": f"2026-10-21T{start}+08:00", "end": f"2026-10-21T{end}+08:00",
                    "operation_count": operations, "evidence_kind": "actual",
                }
                event_path = root / f"{event_id}.event.json"
                event_path.write_text(json.dumps(event), encoding="utf-8")
                self.invoke("record", "--manifest", str(manifest), "--event", str(event_path))
            report_path = jobs / "JOB-001" / "activity-report.json"
            report_request = root / "report-request.json"
            report_request.write_text(json.dumps({
                "schema_version": "1.0", "baseline_runs": [descriptors[0]],
                "candidate_runs": [descriptors[1]], "output_path": str(report_path),
            }), encoding="utf-8")

            result = self.invoke("report", "--request", str(report_request))

            report = json.loads(report_path.read_text(encoding="utf-8"))
            response = json.loads(result.stdout)
            self.assertEqual(response["status"], "reported")
            self.assertAlmostEqual(report["metrics"]["human_hours"]["reduction"], 2 / 3)
            self.assertEqual(report["metrics"]["operations"]["reduction"], 0.5)
            self.assertEqual(report["evidence_kind"], "actual")
            self.assertEqual(report["baseline"]["human_seconds"], 5400)
            self.assertEqual(report["baseline"]["operations"], 4)
            self.assertEqual(report["excluded_costs"]["baseline"]["machine_wait"]["operations"], 0)
            self.assertEqual(report["excluded_costs"]["baseline"]["cache_rerun"]["operations"], 2)
            self.assertEqual(report["excluded_costs"]["baseline"]["preparation"]["operations"], 1)
            overlap = report["category_overlaps"]["baseline"]
            self.assertTrue(any(set(item["categories"]) == {"review", "rework"} and item["overlap_seconds"] == 1800 for item in overlap))

            original_report = report_path.read_bytes()
            self.invoke("report", "--request", str(report_request))
            self.assertEqual(report_path.read_bytes(), original_report)

            report_request_data = json.loads(report_request.read_text(encoding="utf-8"))
            report_request_data["candidate_runs"][0]["completed"] = False
            report_request.write_text(json.dumps(report_request_data), encoding="utf-8")
            self.invoke("report", "--request", str(report_request), expected=4)
            self.assertEqual(report_path.read_bytes(), original_report)
            report_request_data["output_path"] = str(jobs / "JOB-001" / "incomplete-report.json")
            report_request.write_text(json.dumps(report_request_data), encoding="utf-8")
            incomplete_result = self.invoke("report", "--request", str(report_request), expected=2)
            incomplete_report = json.loads(Path(report_request_data["output_path"]).read_text(encoding="utf-8"))
            self.assertEqual(json.loads(incomplete_result.stdout)["status"], "insufficient_evidence")
            self.assertIn("lacks a completion declaration", incomplete_report["evidence_issues"][0])
            self.assertIsNone(incomplete_report["metrics"]["human_hours"]["reduction"])
            self.assertIsNone(incomplete_report["metrics"]["human_hours"]["threshold_met"])

            zero_baseline_event = {
                "schema_version": "1.0", "event_id": "zero-baseline", "job_id": "JOB-001",
                "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "old-zero",
                "stage": "review", "run_id": "baseline-zero", "cold_run": True, "scope_id": "full",
                "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                "start": "2026-10-21T09:00:00+08:00", "end": "2026-10-21T09:30:00+08:00",
                "operation_count": 0, "evidence_kind": "actual",
            }
            zero_event_path = root / "zero-baseline.event.json"
            zero_event_path.write_text(json.dumps(zero_baseline_event), encoding="utf-8")
            self.invoke("record", "--manifest", str(manifest), "--event", str(zero_event_path))
            zero_descriptor = dict(descriptors[0], run_id="baseline-zero", software_version="old-zero")
            zero_descriptor["completion_evidence_ref"] = "local-evidence:baseline-zero"
            report_request_data["baseline_runs"] = [zero_descriptor]
            report_request_data["candidate_runs"] = [dict(descriptors[1], completed=True)]
            report_request_data["output_path"] = str(jobs / "JOB-001" / "zero-baseline-report.json")
            report_request.write_text(json.dumps(report_request_data), encoding="utf-8")
            self.invoke("report", "--request", str(report_request), expected=2)
            zero_report = json.loads(Path(report_request_data["output_path"]).read_text(encoding="utf-8"))
            self.assertEqual(zero_report["metrics"]["human_hours"]["status"], "calculated")
            self.assertEqual(zero_report["metrics"]["human_hours"]["reduction"], 0.0)
            self.assertEqual(zero_report["metrics"]["operations"]["status"], "insufficient_evidence")

            for run_id, version, scope, cold, evidence in (
                ("candidate-sim", "new-sim", "full", True, "test_only"),
                ("candidate-warm", "new-warm", "full", False, "actual"),
                ("candidate-scope", "new-scope", "partial", True, "actual"),
            ):
                event = {
                    "schema_version": "1.0", "event_id": f"event-{run_id}", "job_id": "JOB-001",
                    "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": version,
                    "stage": "review", "run_id": run_id, "cold_run": cold, "scope_id": scope,
                    "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                    "start": "2026-10-21T09:00:00+08:00", "end": "2026-10-21T09:20:00+08:00",
                    "operation_count": 1, "evidence_kind": evidence,
                }
                event_path = root / f"{run_id}.event.json"
                event_path.write_text(json.dumps(event), encoding="utf-8")
                self.invoke("record", "--manifest", str(manifest), "--event", str(event_path))
                descriptor = {
                    "manifest_path": str(manifest), "run_id": run_id, "software_version": version,
                    "scope_id": scope, "delivery_endpoint": "draft", "cold_run": cold,
                    "evidence_kind": evidence, "completed": True, "completion_evidence_ref": f"local-evidence:{run_id}",
                }
                report_request_data["baseline_runs"] = [descriptors[0]]
                report_request_data["candidate_runs"] = [descriptor]
                report_request_data["output_path"] = str(jobs / "JOB-001" / f"{run_id}-report.json")
                report_request.write_text(json.dumps(report_request_data), encoding="utf-8")
                self.invoke("report", "--request", str(report_request), expected=2)
                evidence_report = json.loads(Path(report_request_data["output_path"]).read_text(encoding="utf-8"))
                self.assertEqual(evidence_report["status"], "insufficient_evidence")
                self.assertIsNone(evidence_report["metrics"]["human_hours"]["reduction"])
                if evidence == "test_only":
                    self.assertEqual(evidence_report["evidence_kind"], "test_only")
                if not cold:
                    self.assertTrue(any("cold runs" in item for item in evidence_report["evidence_issues"]))
                if scope != "full":
                    self.assertTrue(any("key sets differ" in item for item in evidence_report["evidence_issues"]))

            report_request_data["baseline_runs"] = [descriptors[0]]
            report_request_data["candidate_runs"] = [descriptors[0]]
            report_request_data["output_path"] = str(jobs / "JOB-001" / "same-run-report.json")
            report_request.write_text(json.dumps(report_request_data), encoding="utf-8")
            self.invoke("report", "--request", str(report_request), expected=2)
            same_run_report = json.loads(Path(report_request_data["output_path"]).read_text(encoding="utf-8"))
            self.assertTrue(any("appears on both" in item for item in same_run_report["evidence_issues"]))
            self.assertIsNone(same_run_report["metrics"]["operations"]["reduction"])

            report_request_data["baseline_runs"] = [descriptors[0], descriptors[0]]
            report_request_data["candidate_runs"] = [descriptors[1]]
            report_request_data["output_path"] = str(jobs / "JOB-001" / "duplicate-pair-report.json")
            report_request.write_text(json.dumps(report_request_data), encoding="utf-8")
            self.invoke("report", "--request", str(report_request), expected=2)
            duplicate_pair_report = json.loads(Path(report_request_data["output_path"]).read_text(encoding="utf-8"))
            self.assertTrue(any("duplicate comparison keys" in item for item in duplicate_pair_report["evidence_issues"]))
            self.assertEqual(duplicate_pair_report["baseline"]["operations"], 0)

    def test_invalid_timestamp_types_return_json_rejection_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = preflight_fixture.JobPreflightCliTests()
            _, jobs, request, _ = helper.prepare(root)
            helper.invoke("register", "--request", str(request))
            event = {
                "schema_version": "1.0", "event_id": "bad-time", "job_id": "JOB-001",
                "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "test-1",
                "stage": "review", "run_id": "run-1", "cold_run": True, "scope_id": "full",
                "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                "start": None, "end": "2026-10-21T09:30:00+08:00", "operation_count": 2, "evidence_kind": "actual",
            }
            event_path = root / "event.json"
            event_path.write_text(json.dumps(event), encoding="utf-8")

            result = self.invoke("record", "--manifest", str(jobs / "JOB-001" / "manifest.json"), "--event", str(event_path), expected=3)

            self.assertEqual(json.loads(result.stdout)["status"], "rejected")
            self.assertNotIn("Traceback", result.stderr)

    def test_activity_log_with_invalid_event_shape_blocks_append(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = preflight_fixture.JobPreflightCliTests()
            _, jobs, request, _ = helper.prepare(root)
            helper.invoke("register", "--request", str(request))
            log_path = jobs / "JOB-001" / "activities.jsonl"
            log_path.write_bytes(b'{}\n')
            event = {
                "schema_version": "1.0", "event_id": "valid", "job_id": "JOB-001",
                "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "test-1",
                "stage": "review", "run_id": "run-1", "cold_run": True, "scope_id": "full",
                "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                "start": "2026-10-21T09:00:00+08:00", "end": "2026-10-21T09:30:00+08:00",
                "operation_count": 2, "evidence_kind": "actual",
            }
            event_path = root / "event.json"
            event_path.write_text(json.dumps(event), encoding="utf-8")

            result = self.invoke("record", "--manifest", str(jobs / "JOB-001" / "manifest.json"), "--event", str(event_path), expected=4)

            self.assertEqual(json.loads(result.stdout)["code"], "corrupt_activity_log")
            self.assertEqual(log_path.read_bytes(), b'{}\n')

    def test_concurrent_event_appends_keep_both_complete_records(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = preflight_fixture.JobPreflightCliTests()
            _, jobs, request, _ = helper.prepare(root)
            helper.invoke("register", "--request", str(request))
            manifest = jobs / "JOB-001" / "manifest.json"
            paths = []
            for index in (1, 2):
                event_path = root / f"event-{index}.json"
                event_path.write_text(json.dumps({
                    "schema_version": "1.0", "event_id": f"parallel-{index}", "job_id": "JOB-001",
                    "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "test-1",
                    "stage": "review", "run_id": "parallel-run", "cold_run": True, "scope_id": "full",
                    "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                    "start": f"2026-10-21T09:0{index}:00+08:00", "end": f"2026-10-21T09:1{index}:00+08:00",
                    "operation_count": 1, "evidence_kind": "actual",
                }), encoding="utf-8")
                paths.append(event_path)

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda path: self.invoke("record", "--manifest", str(manifest), "--event", str(path)), paths))

            self.assertEqual([json.loads(result.stdout)["status"] for result in results], ["recorded", "recorded"])
            lines = (jobs / "JOB-001" / "activities.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual({json.loads(line)["event_id"] for line in lines}, {"parallel-1", "parallel-2"})

    def test_non_ascii_event_id_keeps_cli_response_utf8_under_legacy_console_encoding(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = preflight_fixture.JobPreflightCliTests()
            _, jobs, request, _ = helper.prepare(root)
            helper.invoke("register", "--request", str(request))
            event = {
                "schema_version": "1.0", "event_id": "复核-一", "job_id": "JOB-001",
                "standard_id": "SYNTHETIC-STD", "edition": "2026-test", "software_version": "test-1",
                "stage": "review", "run_id": "run-1", "cold_run": True, "scope_id": "full",
                "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                "start": "2026-10-21T09:00:00+08:00", "end": "2026-10-21T09:30:00+08:00",
                "operation_count": 1, "evidence_kind": "actual",
            }
            event_path = root / "event.json"
            event_path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
            child_env = dict(os.environ)
            child_env["PYTHONIOENCODING"] = "cp1252"

            result = self.invoke("record", "--manifest", str(jobs / "JOB-001" / "manifest.json"), "--event", str(event_path), env=child_env)

            self.assertEqual(json.loads(result.stdout)["event_id"], "复核-一")
            self.assertEqual(json.loads((jobs / "JOB-001" / "activities.jsonl").read_text(encoding="utf-8"))["event_id"], "复核-一")

    def test_multiple_standards_are_summed_before_reduction(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = preflight_fixture.JobPreflightCliTests()
            registrations = []
            for folder, job_id, standard_id in ((root, "JOB-001", "STD-ONE"), (root / "second", "JOB-002", "STD-TWO")):
                folder.mkdir(exist_ok=True)
                _, jobs, request, _ = helper.prepare(folder, job_id=job_id)
                data = json.loads(request.read_text(encoding="utf-8"))
                data["standard_id"] = standard_id
                request.write_text(json.dumps(data), encoding="utf-8")
                helper.invoke("register", "--request", str(request))
                registrations.append((jobs / job_id / "manifest.json", jobs / job_id))

            sides: dict[str, list[dict[str, object]]] = {"baseline": [], "candidate": []}
            for index, (manifest, job_dir) in enumerate(registrations):
                for side, version, start, end, operations in (
                    ("baseline", "old", "09:00:00", "10:00:00" if index == 0 else "10:30:00", 4),
                    ("candidate", "new", "09:00:00", "09:30:00" if index == 0 else "09:45:00", 2),
                ):
                    run_id = f"{side}-{index}"
                    standard = "STD-ONE" if index == 0 else "STD-TWO"
                    event = {
                        "schema_version": "1.0", "event_id": f"event-{run_id}", "job_id": f"JOB-00{index + 1}",
                        "standard_id": standard, "edition": "2026-test", "software_version": version,
                        "stage": "review", "run_id": run_id, "cold_run": True, "scope_id": "full",
                        "delivery_endpoint": "draft", "actor_id": "reviewer-1", "category": "review",
                        "start": f"2026-10-21T{start}+08:00", "end": f"2026-10-21T{end}+08:00",
                        "operation_count": operations, "evidence_kind": "actual",
                    }
                    event_path = root / f"{run_id}.json"
                    event_path.write_text(json.dumps(event), encoding="utf-8")
                    self.invoke("record", "--manifest", str(manifest), "--event", str(event_path))
                    sides[side].append({
                        "manifest_path": str(manifest), "run_id": run_id, "software_version": version,
                        "scope_id": "full", "delivery_endpoint": "draft", "cold_run": True,
                        "evidence_kind": "actual", "completed": True,
                        "completion_evidence_ref": f"local:{run_id}",
                    })
            output = registrations[0][1] / "multi-standard-report.json"
            request = root / "multi-report.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "baseline_runs": sides["baseline"],
                "candidate_runs": sides["candidate"], "output_path": str(output),
            }), encoding="utf-8")

            self.invoke("report", "--request", str(request))

            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["baseline"]["human_hours"], 1.5)
            self.assertEqual(report["candidate"]["human_hours"], 0.75)
            self.assertEqual(report["metrics"]["human_hours"]["reduction"], 0.5)
            self.assertEqual(report["baseline"]["operations"], 8)
            self.assertEqual(report["candidate"]["operations"], 4)
            self.assertEqual(len(report["per_standard"]["baseline"]), 2)
            jsonschema.validate(event, json.loads((ROOT / "schemas" / "activity_event.schema.json").read_text(encoding="utf-8")))
            jsonschema.validate(json.loads(request.read_text(encoding="utf-8")), json.loads((ROOT / "schemas" / "activity_report_request.schema.json").read_text(encoding="utf-8")))
            jsonschema.validate(report, json.loads((ROOT / "schemas" / "activity_report.schema.json").read_text(encoding="utf-8")))
