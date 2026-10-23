"""Public behavior of goldset export, freeze and evaluate commands."""

from __future__ import annotations

import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "goldset.py"


class GoldsetCliTests(unittest.TestCase):
    def invoke(self, args: list[str], expected: int) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
        result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), *args], cwd=ROOT,
            capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        evidence_dir = os.environ.get("ESA_TEST_EVIDENCE_DIR")
        if evidence_dir:
            with (Path(evidence_dir) / "cli-observations.log").open("a", encoding="utf-8") as stream:
                stream.write(f"COMMAND: python -X utf8 scripts/goldset.py {' '.join(args)}\nEXIT: {result.returncode}\n")
                stream.write(f"STDOUT:\n{result.stdout}STDERR:\n{result.stderr}\n")
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_help_lists_the_three_public_stages(self) -> None:
        result = self.invoke(["--help"], 0)
        self.assertIn("export", result.stdout)
        self.assertIn("freeze", result.stdout)
        self.assertIn("evaluate", result.stdout)

    def test_invalid_request_is_rejected_as_structured_json(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            request = Path(temporary) / "request.json"
            request.write_text("{}\n", encoding="utf-8")
            result = self.invoke(["export", "--request", str(request)], 3)
            self.assertEqual(json.loads(result.stdout)["status"], "rejected")

    def test_export_freeze_and_blind_evaluate_preserve_exact_unit_scoring(self) -> None:
        """Exercise the frozen file handoff through all three public CLI stages."""
        from tests.workflow_fixtures import prepare_ready_source, import_controlled_translation
        from tests.test_draft_articles_cli import DraftArticlesCliTests
        sys.path.insert(0, str(ROOT / "scripts"))
        from job_contract import canonical_json
        import hashlib

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)

            def invoke_script(script: str, args: list[str], expected: int) -> dict:
                env = os.environ.copy()
                env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
                run = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / script), *args],
                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8", env=env, check=False)
                self.assertEqual(run.returncode, expected, run.stdout + run.stderr)
                return json.loads(run.stdout)

            manifest, candidate_path, advance_path, candidate = prepare_ready_source(
                root, source_pages=[["if pressure exceeds 5 bar, stop; otherwise do not restart."]])
            block = candidate["blocks"][0]
            translated = import_controlled_translation(root, manifest, candidate_path, advance_path,
                block, "如果压力超过 5 bar，应停止；否则不要重启。", suffix="goldset")
            articles_request = DraftArticlesCliTests().request(root, manifest, candidate_path,
                advance_path, [block["block_id"]], translations=[str(translated)])
            DraftArticlesCliTests().invoke(articles_request, 0)
            articles_stage = manifest.parent / "workflow-stages" / "articles-001" / "stage-manifest.json"

            def traced_payload(task: dict, result_body: dict, task_kind: str, ref: str,
                               model: str = "fixture-model", effort: str = "medium") -> dict:
                digest = hashlib.sha256(canonical_json(result_body)).hexdigest()
                task_ref = ref if ref.startswith("codex-agent:") else f"codex-agent:{ref}"
                base = {"task_ref": task_ref, "turn_or_call_id": ref, "model": model,
                    "effort": effort, "task_id": task["task_id"], "task_kind": task_kind,
                    "request_sha256": task["request_sha256"], "result_content_sha256": digest,
                    "evidence_kind": "test_only"}
                raw_path = root / f"{ref}-raw.json"
                raw_path.write_bytes(canonical_json(base))
                trace = {"schema_version": "1.0", "capture_method": "codex_subagent_tool", **base,
                    "captured_at": "2026-10-23T00:00:00Z",
                    "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
                trace_path = root / f"{ref}-trace.json"
                trace_path.write_bytes(canonical_json(trace))
                return {"schema_version": "1.0", "task_id": task["task_id"], "task_kind": task_kind,
                    "request_sha256": task["request_sha256"], "input_sha256": task["input_sha256"],
                    "producer": {"execution_kind": "controlled_test", "model": model,
                        "effort": effort, "task_ref": task_ref}, "result": result_body,
                    "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
                        "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}

            # Produce a typed requirement stage with an exact, safety-critical source citation.
            req_export = root / "req-export.json"
            req_export.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-req-export", "source_advance_manifest_path": str(advance_path),
                "candidate_stage_manifest_path": str(candidate_path), "block_ids": [block["block_id"]],
                "task_id": "goldset-req-task", "task_kind": "requirements", "source_mode": "ready",
                "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "extractor"},
                "allow_controlled_test": True}), encoding="utf-8")
            invoke_script("requirements_draft.py", ["export", "--request", str(req_export)], 0)
            req_task = json.loads((manifest.parent / "workflow-stages" / "goldset-req-export" / "task.json").read_text(encoding="utf-8"))
            source = block["original_text"]
            source_span = {"block_id": block["block_id"], "start": 0, "end": 1, "quote": source[:1]}
            requirement = {"block_id": block["block_id"], "source_spans": [source_span],
                "summary": "Source states a requirement", "requirement_level": "mandatory", "applicability": "applicable",
                "fields": [{"name": "value", "source_spans": [source_span]}],
                "conditions": [], "exceptions": [], "risk_tier": "safety_critical",
                "rationale": "Synthetic fixture", "topic_id": "pressure", "test_item_ids": ["p1"]}
            req_result_path = root / "req-result.json"
            req_result_path.write_bytes(canonical_json(traced_payload(req_task, {"requirements": [requirement]},
                "requirements", "req-fixture", model="gpt-6.1-sol", effort="high")))
            req_import = root / "req-import.json"
            req_import.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-req-import", "task_stage_manifest_path": str(manifest.parent / "workflow-stages" / "goldset-req-export" / "stage-manifest.json"),
                "result_path": str(req_result_path), "attempt_id": "goldset-req-attempt", "allow_controlled_test": True}), encoding="utf-8")
            invoke_script("requirements_draft.py", ["import", "--request", str(req_import)], 0)
            req_stage_manifest = manifest.parent / "workflow-stages" / "goldset-req-import" / "stage-manifest.json"

            sem_export = root / "sem-export.json"
            sem_export.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-sem-export", "articles_stage_manifest_path": str(articles_stage),
                "block_ids": [block["block_id"]], "context_block_ids": [], "task_id": "goldset-sem-task",
                "expected_producer": {"model": "fixture-model", "effort": "medium", "role": "reviewer"},
                "allow_controlled_test": True}), encoding="utf-8")
            invoke_script("semantic_review.py", ["export", "--request", str(sem_export)], 0)
            sem_task = json.loads((manifest.parent / "workflow-stages" / "goldset-sem-export" / "task.json").read_text(encoding="utf-8"))
            sem_result_path = root / "sem-result.json"
            sem_result_path.write_bytes(canonical_json(traced_payload(sem_task,
                {"blocks": [{"block_id": block["block_id"], "status": "checked", "findings": []}]},
                "semantic_review", "sem-fixture")))
            sem_import = root / "sem-import.json"
            sem_import.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-sem-import", "task_stage_manifest_path": str(manifest.parent / "workflow-stages" / "goldset-sem-export" / "stage-manifest.json"),
                "result_path": str(sem_result_path), "attempt_id": "goldset-sem-attempt", "allow_controlled_test": True}), encoding="utf-8")
            invoke_script("semantic_review.py", ["import", "--request", str(sem_import)], 0)
            sem_stage_manifest = manifest.parent / "workflow-stages" / "goldset-sem-import" / "stage-manifest.json"

            export_req = root / "goldset-export.json"
            export_req.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-export", "requirements_stage_manifest_path": str(req_stage_manifest),
                "semantic_stage_manifest_path": str(sem_stage_manifest), "allow_controlled_test": True}), encoding="utf-8")
            self.invoke(["export", "--request", str(export_req)], 0)
            export_dir = manifest.parent / "workflow-stages" / "goldset-export"
            samples = json.loads((export_dir / "samples.json").read_text(encoding="utf-8"))
            self.assertEqual({item["category"] for item in samples["samples"]},
                {"number", "unit", "negation", "condition", "safety"})
            unit_sample = next(item for item in samples["samples"] if item["category"] == "unit")
            self.assertEqual(unit_sample["source_span"]["quote"], "bar")

            answers = []
            safety_sample = next(item for item in samples["samples"] if item["category"] == "safety")
            number_sample = next(item for item in samples["samples"] if item["category"] == "number")
            for sample in samples["samples"]:
                expected = []
                if sample["category"] in {"unit", "safety", "negation"}:
                    expected = [{"category": sample["category"], "source_span": sample["source_span"],
                        "translation_span": sample["translation_span"]}]
                answers.append({"sample_id": sample["sample_id"], "uncertain": sample["sample_id"] == number_sample["sample_id"],
                    "expected_findings": expected})
            annotation = {"schema_version": "1.0", "samples_sha256": samples["source_sha256"],
                "test_only": True, "human_confirmed": False, "answers": answers}
            # samples_sha256 signs the complete exported document, not the source PDF.
            annotation["samples_sha256"] = hashlib.sha256(canonical_json(samples)).hexdigest()
            annotation_path = root / "annotations.json"
            annotation_path.write_bytes(canonical_json(annotation))
            upgrade_annotations = {**annotation, "test_only": False, "human_confirmed": True,
                "confirmation": {"confirmed_by": "Fixture", "confirmed_at": "2026-10-23T00:00:00Z"}}
            upgrade_annotations_path = root / "upgrade-annotations.json"
            upgrade_annotations_path.write_bytes(canonical_json(upgrade_annotations))
            upgrade_req = root / "goldset-upgrade.json"
            upgrade_req.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-upgrade", "export_stage_manifest_path": str(export_dir / "stage-manifest.json"),
                "annotations_path": str(upgrade_annotations_path), "task_id": "goldset-upgrade-task", "test_only": False,
                "expected_producer": {"model": "fixture-model", "effort": "medium", "role": "reviewer"},
                "allow_controlled_test": True}), encoding="utf-8")
            upgrade_response = self.invoke(["freeze", "--request", str(upgrade_req)], 2)
            self.assertEqual(json.loads(upgrade_response.stdout)["status"], "blocked")
            self.assertFalse((manifest.parent / "workflow-stages" / "goldset-upgrade").exists())
            freeze_req = root / "goldset-freeze.json"
            freeze_req.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-freeze", "export_stage_manifest_path": str(export_dir / "stage-manifest.json"),
                "annotations_path": str(annotation_path), "task_id": "goldset-blind-task", "test_only": True,
                "expected_producer": {"model": "fixture-model", "effort": "medium", "role": "reviewer"},
                "allow_controlled_test": True}), encoding="utf-8")
            self.invoke(["freeze", "--request", str(freeze_req)], 0)
            freeze_dir = manifest.parent / "workflow-stages" / "goldset-freeze"
            blind = json.loads((freeze_dir / "blind-input.json").read_text(encoding="utf-8"))
            self.assertNotIn("expected_findings", json.dumps(blind))
            replay_request = root / "goldset-freeze-replay.json"
            replay = json.loads(freeze_req.read_text(encoding="utf-8"))
            replay["stage_id"] = "goldset-freeze-replay"
            replay_request.write_text(json.dumps(replay), encoding="utf-8")
            replay_run = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "freeze", "--request", str(replay_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(replay_run.returncode, 4, replay_run.stdout + replay_run.stderr)

            model_samples = []
            for sample in blind["samples"]:
                findings = []
                if sample["sample_id"] in {unit_sample["sample_id"], safety_sample["sample_id"]}:
                    finding = {"category": sample["category"], "source_span": sample["source_span"],
                        "translation_span": sample["translation_span"]}
                    findings = [finding, finding] if sample["category"] == "unit" else [finding]
                elif sample["sample_id"] == number_sample["sample_id"]:
                    findings = [{"category": "number", "source_span": sample["source_span"],
                        "translation_span": sample["translation_span"]}]
                elif sample["category"] == "condition":
                    findings = [{"category": "condition", "source_span": sample["source_span"],
                        "translation_span": sample["translation_span"]}]
                model_samples.append({"sample_id": sample["sample_id"], "findings": findings})
            blind_result_body = {"samples": model_samples}
            result_path = root / "goldset-result.json"
            result_path.write_bytes(canonical_json(traced_payload(blind, blind_result_body,
                "semantic_review", "blind-fixture")))
            evaluation_req = root / "goldset-evaluate.json"
            evaluation_req.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-evaluate", "freeze_stage_manifest_path": str(freeze_dir / "stage-manifest.json"),
                "result_path": str(result_path), "allow_controlled_test": True}), encoding="utf-8")
            self.invoke(["evaluate", "--request", str(evaluation_req)], 0)
            report = json.loads((manifest.parent / "workflow-stages" / "goldset-evaluate" / "evaluation-report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["per_category"]["unit"]["TP"], 1)
            self.assertEqual(report["per_category"]["unit"]["FP"], 0)
            self.assertEqual(report["per_category"]["unit"]["FN"], 0)
            self.assertEqual(report["per_category"]["safety"]["TP"], 1)
            self.assertEqual(report["per_category"]["negation"]["FN"], 1)
            self.assertEqual(report["per_category"]["number"]["FP"], 0)
            self.assertEqual(report["per_category"]["number"]["uncertain_count"], 1)
            self.assertEqual(report["per_category"]["number"]["recall_status"], "insufficient_evidence")
            self.assertEqual(report["per_category"]["condition"]["FP"], 1)
            self.assertEqual(report["per_category"]["condition"]["negative_sample_count"], 1)
            self.assertEqual(len(report["per_category"]["negation"]["missed_finding_ids"]), 1)
            replay_eval = json.loads(evaluation_req.read_text(encoding="utf-8"))
            replay_eval["stage_id"] = "goldset-evaluate-replay"
            replay_eval_path = root / "goldset-evaluate-replay.json"
            replay_eval_path.write_text(json.dumps(replay_eval), encoding="utf-8")
            replay_run = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "evaluate", "--request", str(replay_eval_path)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(replay_run.returncode, 4, replay_run.stdout + replay_run.stderr)


