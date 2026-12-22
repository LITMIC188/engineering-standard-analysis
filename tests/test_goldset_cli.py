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


def unicode_cjk_pdf_pages(pages: list[list[str]]) -> bytes:
    """Build a small PDF with a ToUnicode CMap so pypdf extracts exact CJK text."""
    text = "\n".join(line for page in pages for line in page)
    chars = sorted({ord(char) for char in text if char != "\n"})
    cmap = ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        f"{len(chars)} beginbfchar\n" + "".join(f"<{char:04X}> <{char:04X}>\n" for char in chars) +
        "endbfchar\nendcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n").encode("ascii")
    content = "BT /F1 12 Tf 30 80 Td <" + "".join(f"{ord(char):04X}" for char in text if char != "\n") + "> Tj ET"
    stream = content.encode("ascii")
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 300] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /Identity-H /DescendantFonts [6 0 R] /ToUnicode 8 0 R >>",
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /STSong-Light /CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> /FontDescriptor 7 0 R /CIDToGIDMap /Identity >>",
        b"<< /Type /FontDescriptor /FontName /STSong-Light /Flags 4 /FontBBox [0 -200 1000 900] /ItalicAngle 0 /Ascent 800 /Descent -200 /CapHeight 700 /StemV 80 >>",
        b"<< /Length " + str(len(cmap)).encode() + b" >>\nstream\n" + cmap + b"endstream"]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    pdf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(pdf)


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

    def test_chinese_source_only_export_without_translation(self) -> None:
        """A typed Chinese source scope can produce source-only annotation candidates."""
        from tests.workflow_fixtures import prepare_ready_source
        sys.path.insert(0, str(ROOT / "scripts"))
        from job_contract import canonical_json
        import hashlib

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            import tests.workflow_fixtures as fixtures
            regular_pdf_builder = fixtures.text_pdf_pages
            fixtures.text_pdf_pages = unicode_cjk_pdf_pages
            try:
                manifest, candidate_path, advance_path, candidate = prepare_ready_source(
                    root, source_lang="zh", source_pages=[["若压力超过5 bar，则停止；不得重启。 fromP1to15o0kPa. 12V 5s 10min 20h"]])
            finally:
                fixtures.text_pdf_pages = regular_pdf_builder
            block = candidate["blocks"][0]
            self.assertEqual(block["original_text"], "若压力超过5 bar，则停止；不得重启。 fromP1to15o0kPa. 12V 5s 10min 20h")
            req_export = root / "req-export.json"
            req_export.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "source-only-req-export", "source_advance_manifest_path": str(advance_path),
                "candidate_stage_manifest_path": str(candidate_path), "block_ids": [block["block_id"]],
                "task_id": "source-only-req-task", "task_kind": "requirements", "source_mode": "ready",
                "expected_producer": {"model": "gpt-6.1-sol", "effort": "high", "role": "extractor"},
                "allow_controlled_test": True}), encoding="utf-8")
            req_cli = ROOT / "scripts" / "requirements_draft.py"
            env = os.environ.copy()
            env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
            def run(script: Path, args: list[str], expected: int) -> dict:
                result = subprocess.run([sys.executable, "-X", "utf8", str(script), *args], cwd=ROOT,
                    capture_output=True, text=True, encoding="utf-8", env=env, check=False)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                return json.loads(result.stdout)
            run(req_cli, ["export", "--request", str(req_export)], 0)
            req_task = json.loads((manifest.parent / "workflow-stages" / "source-only-req-export" / "task.json").read_text(encoding="utf-8"))
            span = {"block_id": block["block_id"], "start": 5, "end": 6, "quote": "5"}
            requirement = {"block_id": block["block_id"], "source_spans": [span], "summary": "安全要求",
                "requirement_level": "mandatory", "applicability": "applicable",
                "fields": [{"name": "action", "source_spans": [span]}],
                "conditions": [], "exceptions": [], "risk_tier": "safety_critical", "rationale": "fixture",
                "topic_id": "pressure", "test_item_ids": ["test-pressure"]}
            body = {"requirements": [requirement]}
            digest = hashlib.sha256(canonical_json(body)).hexdigest()
            task_ref = "codex-agent:source-only-req"
            trace_base = {"task_ref": task_ref, "turn_or_call_id": "source-only-req", "model": "gpt-6.1-sol",
                "effort": "high", "task_id": req_task["task_id"], "task_kind": "requirements",
                "request_sha256": req_task["request_sha256"], "result_content_sha256": digest,
                "evidence_kind": "test_only"}
            raw_path = root / "req-raw.json"
            raw_path.write_bytes(canonical_json(trace_base))
            trace_path = root / "req-trace.json"
            trace_path.write_bytes(canonical_json({"schema_version": "1.0", "capture_method": "codex_subagent_tool",
                **trace_base, "captured_at": "2026-10-23T00:00:00Z",
                "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}))
            result_path = root / "req-result.json"
            result_path.write_bytes(canonical_json({"schema_version": "1.0", "task_id": req_task["task_id"],
                "task_kind": "requirements", "request_sha256": req_task["request_sha256"],
                "input_sha256": req_task["input_sha256"], "producer": {"execution_kind": "controlled_test",
                    "model": "gpt-6.1-sol", "effort": "high", "task_ref": task_ref}, "result": body,
                "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
                    "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}))
            req_import = root / "req-import.json"
            req_import.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "source-only-req-import", "task_stage_manifest_path": str(manifest.parent / "workflow-stages" / "source-only-req-export" / "stage-manifest.json"),
                "result_path": str(result_path), "attempt_id": "source-only-req-attempt", "allow_controlled_test": True}), encoding="utf-8")
            run(req_cli, ["import", "--request", str(req_import)], 0)
            export_req = root / "goldset-export.json"
            export_req.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "source-only-goldset-export", "requirements_stage_manifest_path": str(manifest.parent / "workflow-stages" / "source-only-req-import" / "stage-manifest.json"),
                "source_only": True, "allow_controlled_test": True}), encoding="utf-8")
            run(CLI, ["export", "--request", str(export_req)], 0)
            samples = json.loads((manifest.parent / "workflow-stages" / "source-only-goldset-export" / "samples.json").read_text(encoding="utf-8"))
            self.assertEqual({item["category"] for item in samples["samples"]},
                {"number", "unit", "negation", "condition", "safety"})
            number_sample = next(item for item in samples["samples"] if item["category"] == "number")
            self.assertTrue(any(item["category"] == "safety" and item["source_span"] == number_sample["source_span"]
                for item in samples["samples"]))
            self.assertTrue(any(item["category"] == "negation" for item in samples["samples"]))
            self.assertTrue(all(item["translation_required"] is False and item["translation_span"] is None and item["translation_text"] is None for item in samples["samples"]))
            self.assertTrue(all(item["source_locator"]["sha256"] == candidate["source"]["sha256"] for item in samples["samples"]))
            self.assertEqual(samples["source_mode"], "source_only")
            # An opt-in scanner finds OCR-confused numeric tokens without rewriting them.
            legacy_bytes = (manifest.parent / "workflow-stages" / "source-only-goldset-export" / "samples.json").read_bytes()
            self.assertFalse(any(item["source_span"]["quote"] == "15o0" for item in samples["samples"]))
            scan_request = root / "goldset-ocr-risk-export.json"
            scan_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "source-only-ocr-risk-export", "requirements_stage_manifest_path": str(manifest.parent / "workflow-stages" / "source-only-req-import" / "stage-manifest.json"),
                "source_only": True, "candidate_scan_policy": "ocr_risk_v2", "allow_controlled_test": True}), encoding="utf-8")
            run(CLI, ["export", "--request", str(scan_request)], 0)
            scan_stage = manifest.parent / "workflow-stages" / "source-only-ocr-risk-export" / "stage-manifest.json"
            from goldset import load_goldset_stage
            scanned = load_goldset_stage(scan_stage, allow_controlled_test=True)["samples"]
            self.assertEqual(scanned["candidate_scan_policy"], "ocr_risk_v2")
            confused = next(item for item in scanned["samples"] if item["source_span"]["quote"] == "15o0")
            self.assertEqual(confused["category"], "number")
            self.assertEqual(confused["source_text"], block["original_text"])
            self.assertNotIn("expected_findings", confused)
            for token, quote in (("12V", "12"), ("5s", "5"), ("10min", "10"), ("20h", "20")):
                start = block["original_text"].index(token)
                self.assertTrue(any(item["category"] == "number" and item["source_span"] ==
                    {"start": start, "end": start + len(quote), "quote": quote} for item in scanned["samples"]), token)
            self.assertEqual((manifest.parent / "workflow-stages" / "source-only-goldset-export" / "samples.json").read_bytes(), legacy_bytes)
            legacy_stage = manifest.parent / "workflow-stages" / "source-only-goldset-export" / "stage-manifest.json"
            self.assertEqual(load_goldset_stage(legacy_stage, allow_controlled_test=True)["samples"], samples)
            scanned_annotations = root / "ocr-risk-annotations.json"
            scanned_annotations.write_bytes(canonical_json({"schema_version": "1.0",
                "samples_sha256": hashlib.sha256(canonical_json(scanned)).hexdigest(), "test_only": True,
                "human_confirmed": False, "answers": [{"sample_id": item["sample_id"], "uncertain": False,
                    "expected_findings": []} for item in scanned["samples"]]}))
            scan_freeze = root / "ocr-risk-freeze.json"
            scan_freeze.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "ocr-risk-freeze", "export_stage_manifest_path": str(scan_stage),
                "annotations_path": str(scanned_annotations), "test_only": True, "task_id": "ocr-risk-blind",
                "expected_producer": {"model": "fixture-model", "effort": "medium", "role": "reviewer"},
                "allow_controlled_test": True}), encoding="utf-8")
            run(CLI, ["freeze", "--request", str(scan_freeze)], 0)
            scanned_frozen = load_goldset_stage(manifest.parent / "workflow-stages" / "ocr-risk-freeze" / "stage-manifest.json", allow_controlled_test=True)
            self.assertEqual(scanned_frozen["blind-input.json"]["candidate_scan_policy"], "ocr_risk_v2")
            self.assertEqual(scanned_frozen["goldset-manifest.json"]["candidate_scan_policy"], "ocr_risk_v2")
            from workflow_contract import WorkflowError
            policy_request_bytes = scan_request.read_bytes()
            altered = json.loads(policy_request_bytes)
            altered["candidate_scan_policy"] = "legacy_v1"
            scan_request.write_bytes(canonical_json(altered))
            with self.assertRaises(WorkflowError):
                load_goldset_stage(scan_stage, allow_controlled_test=True)
            scan_request.write_bytes(policy_request_bytes)
            negation = next(item for item in samples["samples"] if item["category"] == "negation")
            annotation = {"schema_version": "1.0", "samples_sha256": hashlib.sha256(canonical_json(samples)).hexdigest(),
                "test_only": True, "human_confirmed": False, "answers": [
                    {"sample_id": item["sample_id"], "uncertain": False,
                     "expected_findings": ([{"category": "negation", "source_span": item["source_span"], "translation_span": None}]
                        if item["sample_id"] == negation["sample_id"] else [])} for item in samples["samples"]]}
            annotation_path = root / "source-only-annotations.json"
            annotation_path.write_bytes(canonical_json(annotation))
            export_stage_manifest = manifest.parent / "workflow-stages" / "source-only-goldset-export" / "stage-manifest.json"
            freeze_req = root / "source-only-freeze.json"
            freeze_req.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "source-only-freeze", "export_stage_manifest_path": str(export_stage_manifest),
                "annotations_path": str(annotation_path), "test_only": True, "task_id": "source-only-blind-task",
                "expected_producer": {"model": "fixture-model", "effort": "medium", "role": "reviewer"},
                "allow_controlled_test": True}), encoding="utf-8")
            run(CLI, ["freeze", "--request", str(freeze_req)], 0)
            freeze_dir = manifest.parent / "workflow-stages" / "source-only-freeze"
            blind = json.loads((freeze_dir / "blind-input.json").read_text(encoding="utf-8"))
            self.assertTrue(all(item["translation_span"] is None and item["translation_text"] is None for item in blind["samples"]))
            self.assertEqual(blind["source_mode"], "source_only")
            result_body = {"samples": [{"sample_id": item["sample_id"], "findings": (
                [{"category": "negation", "source_span": item["source_span"], "translation_span": None}]
                if item["sample_id"] == negation["sample_id"] else [])} for item in blind["samples"]]}
            result_digest = hashlib.sha256(canonical_json(result_body)).hexdigest()
            task_ref = "codex-agent:source-only-blind"
            trace_base = {"task_ref": task_ref, "turn_or_call_id": "source-only-blind", "model": "fixture-model",
                "effort": "medium", "task_id": blind["task_id"], "task_kind": "semantic_review",
                "request_sha256": blind["request_sha256"], "result_content_sha256": result_digest,
                "evidence_kind": "test_only"}
            raw_path = root / "blind-raw.json"
            raw_path.write_bytes(canonical_json(trace_base))
            trace_path = root / "blind-trace.json"
            trace_path.write_bytes(canonical_json({"schema_version": "1.0", "capture_method": "codex_subagent_tool",
                **trace_base, "captured_at": "2026-10-23T00:00:00Z",
                "raw_record": {"path": str(raw_path), "sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest()}}))
            result_path = root / "source-only-result.json"
            result_path.write_bytes(canonical_json({"schema_version": "1.0", "task_id": blind["task_id"],
                "task_kind": "semantic_review", "request_sha256": blind["request_sha256"],
                "input_sha256": blind["input_sha256"], "producer": {"execution_kind": "controlled_test",
                    "model": "fixture-model", "effort": "medium", "task_ref": task_ref}, "result": result_body,
                "evidence_refs": [{"kind": "codex_task_trace", "path": str(trace_path),
                    "sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}))
            evaluate_req = root / "source-only-evaluate.json"
            evaluate_req.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "source-only-evaluate", "freeze_stage_manifest_path": str(freeze_dir / "stage-manifest.json"),
                "result_path": str(result_path), "allow_controlled_test": True}), encoding="utf-8")
            run(CLI, ["evaluate", "--request", str(evaluate_req)], 0)
            report = json.loads((manifest.parent / "workflow-stages" / "source-only-evaluate" / "evaluation-report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["per_category"]["negation"]["TP"], 1)
            self.assertEqual(report["execution_kind"], "controlled_test")
            self.assertEqual(report["source_mode"], "source_only")
            # Versioned exports also survive the public freeze -> blind evaluation handoff.
            scan_blind = scanned_frozen["blind-input.json"]
            scan_body = {"samples": [{"sample_id": item["sample_id"], "findings": []} for item in scan_blind["samples"]]}
            scan_trace_base = {**trace_base, "task_ref": "codex-agent:ocr-risk-blind", "turn_or_call_id": "ocr-risk-blind",
                "task_id": scan_blind["task_id"], "request_sha256": scan_blind["request_sha256"],
                "result_content_sha256": hashlib.sha256(canonical_json(scan_body)).hexdigest()}
            scan_raw = root / "ocr-risk-blind-raw.json"
            scan_raw.write_bytes(canonical_json(scan_trace_base))
            scan_trace = root / "ocr-risk-blind-trace.json"
            scan_trace.write_bytes(canonical_json({"schema_version": "1.0", "capture_method": "codex_subagent_tool",
                **scan_trace_base, "captured_at": "2026-10-23T00:00:00Z",
                "raw_record": {"path": str(scan_raw), "sha256": hashlib.sha256(scan_raw.read_bytes()).hexdigest()}}))
            scan_result = root / "ocr-risk-blind-result.json"
            scan_result.write_bytes(canonical_json({"schema_version": "1.0", "task_id": scan_blind["task_id"],
                "task_kind": "semantic_review", "request_sha256": scan_blind["request_sha256"],
                "input_sha256": scan_blind["input_sha256"], "producer": {"execution_kind": "controlled_test",
                    "model": "fixture-model", "effort": "medium", "task_ref": scan_trace_base["task_ref"]}, "result": scan_body,
                "evidence_refs": [{"kind": "codex_task_trace", "path": str(scan_trace),
                    "sha256": hashlib.sha256(scan_trace.read_bytes()).hexdigest()}]}))
            scan_evaluate = root / "ocr-risk-evaluate.json"
            scan_evaluate.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "ocr-risk-evaluate", "freeze_stage_manifest_path": str(manifest.parent / "workflow-stages" / "ocr-risk-freeze" / "stage-manifest.json"),
                "result_path": str(scan_result), "allow_controlled_test": True}), encoding="utf-8")
            run(CLI, ["evaluate", "--request", str(scan_evaluate)], 0)
            scan_report = load_goldset_stage(manifest.parent / "workflow-stages" / "ocr-risk-evaluate" / "stage-manifest.json", allow_controlled_test=True)["report"]
            self.assertEqual(scan_report["candidate_scan_policy"], "ocr_risk_v2")
            self.assertEqual(scan_report["denominator"], 0)
            self.assertEqual(scan_report["per_category"]["number"]["recall_status"], "insufficient_evidence")

            invalid_translation_freeze = json.loads(freeze_req.read_text(encoding="utf-8"))
            invalid_translation_freeze.update({"stage_id": "source-only-freeze-invalid-translation",
                "task_id": "source-only-invalid-translation-task"})
            invalid_translation_freeze_path = root / "source-only-freeze-invalid-translation.json"
            invalid_translation_freeze_path.write_text(json.dumps(invalid_translation_freeze), encoding="utf-8")
            run(CLI, ["freeze", "--request", str(invalid_translation_freeze_path)], 0)
            invalid_translation_dir = manifest.parent / "workflow-stages" / "source-only-freeze-invalid-translation"
            invalid_translation_blind = json.loads((invalid_translation_dir / "blind-input.json").read_text(encoding="utf-8"))
            invalid_translation_body = {"samples": [{"sample_id": item["sample_id"], "findings": (
                [{"category": "negation", "source_span": item["source_span"],
                    "translation_span": {"start": 0, "end": 1, "quote": "x"}}]
                if item["sample_id"] == negation["sample_id"] else [])} for item in invalid_translation_blind["samples"]]}
            invalid_translation_digest = hashlib.sha256(canonical_json(invalid_translation_body)).hexdigest()
            invalid_translation_ref = "codex-agent:source-only-invalid-translation"
            invalid_translation_trace_base = {"task_ref": invalid_translation_ref, "turn_or_call_id": "source-only-invalid-translation",
                "model": "fixture-model", "effort": "medium", "task_id": invalid_translation_blind["task_id"],
                "task_kind": "semantic_review", "request_sha256": invalid_translation_blind["request_sha256"],
                "result_content_sha256": invalid_translation_digest, "evidence_kind": "test_only"}
            invalid_translation_raw = root / "invalid-translation-raw.json"
            invalid_translation_raw.write_bytes(canonical_json(invalid_translation_trace_base))
            invalid_translation_trace = root / "invalid-translation-trace.json"
            invalid_translation_trace.write_bytes(canonical_json({"schema_version": "1.0", "capture_method": "codex_subagent_tool",
                **invalid_translation_trace_base, "captured_at": "2026-10-23T00:00:00Z",
                "raw_record": {"path": str(invalid_translation_raw),
                    "sha256": hashlib.sha256(invalid_translation_raw.read_bytes()).hexdigest()}}))
            invalid_translation_result = root / "invalid-translation-result.json"
            invalid_translation_result.write_bytes(canonical_json({"schema_version": "1.0",
                "task_id": invalid_translation_blind["task_id"], "task_kind": "semantic_review",
                "request_sha256": invalid_translation_blind["request_sha256"],
                "input_sha256": invalid_translation_blind["input_sha256"],
                "producer": {"execution_kind": "controlled_test", "model": "fixture-model", "effort": "medium",
                    "task_ref": invalid_translation_ref}, "result": invalid_translation_body,
                "evidence_refs": [{"kind": "codex_task_trace", "path": str(invalid_translation_trace),
                    "sha256": hashlib.sha256(invalid_translation_trace.read_bytes()).hexdigest()}]}))
            invalid_translation_eval = root / "invalid-translation-evaluate.json"
            invalid_translation_eval.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "source-only-evaluate-invalid-translation",
                "freeze_stage_manifest_path": str(invalid_translation_dir / "stage-manifest.json"),
                "result_path": str(invalid_translation_result), "allow_controlled_test": True}), encoding="utf-8")
            invalid_translation_response = run(CLI, ["evaluate", "--request", str(invalid_translation_eval)], 3)
            self.assertEqual(invalid_translation_response["code"], "evaluation_span_invalid")

    def test_cross_block_safety_spans_keep_each_blocks_text_and_locator(self) -> None:
        sys.path.insert(0, str(ROOT / "scripts"))
        from job_contract import canonical_json
        from tests.test_source_advance_cli import SourceAdvanceCliTests
        from tests.evaluation_fixtures import _run, _trace
        from goldset import load_goldset_stage

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = SourceAdvanceCliTests()
            manifest, candidate, review, source = fixture.prepare_pipeline(root, second_page=True)
            advance_dir, response = fixture.advance(root, manifest, candidate, review, allow_controlled_test=True)
            self.assertEqual(response["status"], "complete")
            advance = advance_dir / "stage-manifest.json"
            blocks = source["blocks"]
            self.assertEqual(len(blocks), 2)
            stages = manifest.parent / "workflow-stages"
            request = root / "cross-block-req-export.json"
            request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "cross-block-req-export", "candidate_stage_manifest_path": str(candidate),
                "source_advance_manifest_path": str(advance), "block_ids": [b["block_id"] for b in blocks],
                "task_id": "cross-block-req-task", "task_kind": "requirements", "source_mode": "ready",
                "expected_producer": {"model": "gpt-6-luna", "effort": "medium", "role": "extractor"},
                "allow_controlled_test": True}))
            _run("requirements_draft.py", "export", "--request", str(request))
            task = json.loads((stages / "cross-block-req-export" / "task.json").read_text(encoding="utf-8"))
            spans = [{"block_id": b["block_id"], "start": 0, "end": len(b["original_text"]),
                "quote": b["original_text"]} for b in blocks]
            requirement = {"block_id": blocks[0]["block_id"], "source_spans": spans,
                "summary": "Synthetic requirement spans two source blocks", "requirement_level": "mandatory",
                "applicability": "applicable", "fields": [{"name": "criterion", "source_spans": spans}],
                "conditions": [], "exceptions": [], "risk_tier": "safety_critical",
                "rationale": "Controlled cross-block fixture", "topic_id": "safety", "test_item_ids": ["safety-test"]}
            result_path = root / "cross-block-result.json"
            result_path.write_bytes(canonical_json(_trace(root, task, {"requirements": [requirement]}, "cross-block")))
            request = root / "cross-block-req-import.json"
            request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "cross-block-req-import", "task_stage_manifest_path": str(stages / "cross-block-req-export" / "stage-manifest.json"),
                "result_path": str(result_path), "attempt_id": "cross-block-attempt", "allow_controlled_test": True}))
            _run("requirements_draft.py", "import", "--request", str(request))
            request = root / "cross-block-goldset-export.json"
            request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "cross-block-goldset-export", "requirements_stage_manifest_path": str(stages / "cross-block-req-import" / "stage-manifest.json"),
                "source_only": True, "allow_controlled_test": True}))
            self.invoke(["export", "--request", str(request)], 0)
            loaded = load_goldset_stage(stages / "cross-block-goldset-export" / "stage-manifest.json", allow_controlled_test=True)
            safety = [row for row in loaded["samples"]["samples"] if row["category"] == "safety"]
            self.assertEqual({row["block_id"] for row in safety}, {b["block_id"] for b in blocks})
            self.assertEqual(len(safety), 2)
            by_id = {b["block_id"]: b for b in blocks}
            for row in safety:
                block = by_id[row["block_id"]]
                self.assertEqual(row["source_text"], block["original_text"])
                self.assertEqual(row["source_span"], {k: v for k, v in next(span for span in spans if span["block_id"] == row["block_id"]).items() if k != "block_id"})
                self.assertEqual(row["source_locator"]["pdf_page"], block["source"]["pdf_page"])
                self.assertEqual(row["source_text"][row["source_span"]["start"]:row["source_span"]["end"]], row["source_span"]["quote"])

    def test_pending_evaluation_pair_keeps_its_restrictions_through_goldset(self) -> None:
        sys.path.insert(0, str(ROOT / "scripts"))
        from job_contract import canonical_json
        from tests.evaluation_fixtures import prepare_evaluation_articles, _run, _trace
        from goldset import load_goldset_stage
        import hashlib

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = prepare_evaluation_articles(root)
            manifest = fixture["manifest"]
            stages = manifest.parent / "workflow-stages"
            bid = fixture["block"]["block_id"]
            request = root / "paired-semantic-export.json"
            request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "paired-semantic-export", "articles_stage_manifest_path": str(fixture["articles_stage_manifest_path"]),
                "block_ids": [bid], "context_block_ids": [], "task_id": "paired-semantic-task",
                "expected_producer": {"model": "gpt-6-luna", "effort": "medium", "role": "reviewer"},
                "allow_controlled_test": True}))
            _run("semantic_review.py", "export", "--request", str(request))
            task = json.loads((stages / "paired-semantic-export" / "task.json").read_text(encoding="utf-8"))
            result_path = root / "paired-semantic-result.json"
            result_path.write_bytes(canonical_json(_trace(root, task,
                {"blocks": [{"block_id": bid, "status": "checked", "findings": []}]}, "paired-semantic")))
            request = root / "paired-semantic-import.json"
            request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "paired-semantic-import", "task_stage_manifest_path": str(stages / "paired-semantic-export" / "stage-manifest.json"),
                "result_path": str(result_path), "attempt_id": "paired-semantic-attempt", "allow_controlled_test": True}))
            _run("semantic_review.py", "import", "--request", str(request))
            request = root / "paired-goldset-export.json"
            request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "paired-goldset-export", "requirements_stage_manifest_path": str(fixture["requirements_stage_manifest_path"]),
                "semantic_stage_manifest_path": str(stages / "paired-semantic-import" / "stage-manifest.json"),
                "allow_controlled_test": True}))
            self.invoke(["export", "--request", str(request)], 0)
            exported = load_goldset_stage(stages / "paired-goldset-export" / "stage-manifest.json", allow_controlled_test=True)
            samples = exported["samples"]
            self.assertTrue(samples["evaluation_only"])
            self.assertEqual(samples["candidate_scan_policy"], "ocr_risk_v2")
            legacy_request = root / "paired-legacy-request.json"
            legacy_request.write_bytes(canonical_json({**json.loads(request.read_bytes()),
                "stage_id": "paired-legacy-rejected", "candidate_scan_policy": "legacy_v1"}))
            rejected = self.invoke(["export", "--request", str(legacy_request)], 3)
            self.assertEqual(json.loads(rejected.stdout)["code"], "candidate_scan_policy_invalid")
            self.assertEqual(samples["source_status"], "source_pending_review")
            self.assertFalse(samples["pass_eligible"])
            self.assertFalse(samples["human_reviewed"])
            self.assertTrue(any(row["category"] == "safety" for row in samples["samples"]))
            annotation_path = root / "paired-annotations.json"
            annotation_path.write_bytes(canonical_json({"schema_version": "1.0",
                "samples_sha256": hashlib.sha256(canonical_json(samples)).hexdigest(), "human_confirmed": False,
                "test_only": True, "answers": [{"sample_id": row["sample_id"], "uncertain": False,
                    "expected_findings": []} for row in samples["samples"]]}))
            request = root / "paired-freeze.json"
            request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "paired-freeze", "export_stage_manifest_path": str(stages / "paired-goldset-export" / "stage-manifest.json"),
                "annotations_path": str(annotation_path), "test_only": True, "task_id": "paired-blind-task",
                "expected_producer": {"model": "gpt-6-luna", "effort": "medium", "role": "reviewer"}, "allow_controlled_test": True}))
            self.invoke(["freeze", "--request", str(request)], 0)
            frozen = load_goldset_stage(stages / "paired-freeze" / "stage-manifest.json", allow_controlled_test=True)
            for document in (frozen["blind-input.json"], frozen["goldset-manifest.json"]):
                self.assertTrue(document["evaluation_only"])
                self.assertEqual(document["source_status"], "source_pending_review")
                self.assertFalse(document["pass_eligible"])
                self.assertFalse(document["human_reviewed"])
            blind = frozen["blind-input.json"]
            result_path = root / "paired-blind-result.json"
            result_path.write_bytes(canonical_json(_trace(root, blind,
                {"samples": [{"sample_id": row["sample_id"], "findings": []} for row in blind["samples"]]}, "paired-blind")))
            request = root / "paired-evaluate.json"
            request.write_bytes(canonical_json({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "paired-evaluate", "freeze_stage_manifest_path": str(stages / "paired-freeze" / "stage-manifest.json"),
                "result_path": str(result_path), "allow_controlled_test": True}))
            self.invoke(["evaluate", "--request", str(request)], 0)
            report = load_goldset_stage(stages / "paired-evaluate" / "stage-manifest.json", allow_controlled_test=True)["report"]
            self.assertTrue(report["evaluation_only"])
            self.assertEqual(report["source_status"], "source_pending_review")
            self.assertFalse(report["pass_eligible"])
            self.assertFalse(report["human_reviewed"])
            self.assertEqual(report["per_category"]["safety"]["recall_status"], "insufficient_evidence")

            # A new blind task can carry reviewing instructions without changing the frozen labels.
            legacy_path = stages / "paired-freeze" / "blind-input.json"
            legacy_bytes = legacy_path.read_bytes()
            self.assertEqual(blind["prompt_version"], "goldset-1.0")
            self.assertNotIn("instructions", blind)
            new_request = root / "guided-freeze.json"
            new_request.write_bytes(canonical_json({
                **json.loads((root / "paired-freeze.json").read_bytes()),
                "stage_id": "guided-freeze", "task_id": "guided-blind-task", "prompt_version": "goldset-1.1",
            }))
            self.invoke(["freeze", "--request", str(new_request)], 0)
            guided_dir = stages / "guided-freeze"
            guided = json.loads((guided_dir / "blind-input.json").read_bytes())
            self.assertEqual(guided["prompt_version"], "goldset-1.1")
            self.assertEqual(set(guided["instructions"]["categories"]), {"number", "unit", "negation", "condition", "safety"})
            self.assertIn("qualifier", guided["instructions"]["categories"]["safety"])
            self.assertEqual(guided["samples"], blind["samples"])
            self.assertEqual(guided["input_sha256"], blind["input_sha256"])
            self.assertEqual((guided_dir / "answers.json").read_bytes(), (legacy_path.parent / "answers.json").read_bytes())
            for secret in ("expected_findings", "annotations_path", "answers_sha256"):
                self.assertNotIn(secret, json.dumps(guided))
            guided_result = root / "guided-result.json"
            guided_result.write_bytes(canonical_json(_trace(root, guided, {
                "samples": [{"sample_id": row["sample_id"], "findings": []} for row in guided["samples"]],
            }, "guided-blind")))
            eval_req = root / "guided-evaluate.json"
            eval_req.write_bytes(canonical_json({
                **json.loads(request.read_bytes()), "stage_id": "guided-evaluate",
                "freeze_stage_manifest_path": str(guided_dir / "stage-manifest.json"), "result_path": str(guided_result),
            }))
            self.invoke(["evaluate", "--request", str(eval_req)], 0)
            guided_report = json.loads((stages / "guided-evaluate" / "evaluation-report.json").read_bytes())
            self.assertEqual(guided_report["per_category"], report["per_category"])
            self.assertEqual(legacy_path.read_bytes(), legacy_bytes)
            guided["instructions"]["categories"]["safety"] = "Use a different review procedure."
            (guided_dir / "blind-input.json").write_bytes(canonical_json(guided))
            altered_eval = root / "altered-guidance-evaluate.json"
            altered_eval.write_bytes(canonical_json({
                **json.loads(eval_req.read_bytes()), "stage_id": "altered-guidance-evaluate",
            }))
            rejected = self.invoke(["evaluate", "--request", str(altered_eval)], 4)
            self.assertEqual(json.loads(rejected.stdout)["code"], "stage_conflict")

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
            self.assertEqual(samples["execution_kind"], "controlled_test")
            self.assertEqual(samples["input_kind"], "synthetic")
            self.assertTrue(samples["test_only"])
            self.assertEqual(samples["source_mode"], "paired_translation")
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
            self.assertNotIn("answers_sha256", blind)
            self.assertNotIn("answers.json", json.dumps(blind))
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
            self.assertEqual(report["per_category"]["unit"]["denominator"], 1)
            self.assertEqual(report["per_category"]["safety"]["TP"], 1)
            self.assertEqual(report["per_category"]["negation"]["FN"], 1)
            self.assertEqual(report["per_category"]["number"]["FP"], 0)
            self.assertEqual(report["per_category"]["number"]["uncertain_count"], 1)
            self.assertEqual(report["per_category"]["number"]["recall_status"], "insufficient_evidence")
            self.assertEqual(report["per_category"]["condition"]["FP"], 1)
            self.assertEqual(report["per_category"]["condition"]["negative_sample_count"], 1)
            self.assertEqual(len(report["per_category"]["negation"]["missed_finding_ids"]), 1)
            missed = report["per_category"]["negation"]["missed_findings"][0]
            self.assertEqual((missed["sample_id"], missed["category"], missed["source_span"]["quote"]),
                (next(item["sample_id"] for item in samples["samples"] if item["category"] == "negation"), "negation", "not"))
            self.assertEqual(missed["translation_span"]["quote"], unit_sample["translation_text"])
            self.assertEqual(report["missed_finding_ids"], [missed["finding_id"]])
            self.assertEqual(report["missed_findings"], [missed])
            self.assertEqual(report["execution_kind"], "controlled_test")
            self.assertEqual(report["requirements_execution_kind"], "controlled_test")
            self.assertEqual(report["model_execution_kind"], "controlled_test")

            # A new frozen task without an execution trace is reportable but unscored.
            no_trace_freeze_req = json.loads(freeze_req.read_text(encoding="utf-8"))
            no_trace_freeze_req.update({"stage_id": "goldset-freeze-no-trace", "task_id": "goldset-blind-no-trace"})
            no_trace_freeze_path = root / "goldset-freeze-no-trace.json"
            no_trace_freeze_path.write_text(json.dumps(no_trace_freeze_req), encoding="utf-8")
            self.invoke(["freeze", "--request", str(no_trace_freeze_path)], 0)
            no_trace_freeze_dir = manifest.parent / "workflow-stages" / "goldset-freeze-no-trace"
            no_trace_blind = json.loads((no_trace_freeze_dir / "blind-input.json").read_text(encoding="utf-8"))
            no_trace_body = {"samples": [{"sample_id": sample["sample_id"], "findings": []}
                for sample in no_trace_blind["samples"]]}
            no_trace_result = traced_payload(no_trace_blind, no_trace_body, "semantic_review", "no-trace-fixture")
            no_trace_result["evidence_refs"] = []
            no_trace_result_path = root / "no-trace-result.json"
            no_trace_result_path.write_bytes(canonical_json(no_trace_result))
            no_trace_eval_req = root / "no-trace-evaluate.json"
            no_trace_eval_req.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-evaluate-no-trace", "freeze_stage_manifest_path": str(no_trace_freeze_dir / "stage-manifest.json"),
                "result_path": str(no_trace_result_path), "allow_controlled_test": True}), encoding="utf-8")
            no_trace_response = self.invoke(["evaluate", "--request", str(no_trace_eval_req)], 2)
            self.assertEqual(json.loads(no_trace_response.stdout)["code"], "insufficient_evidence")
            no_trace_report = json.loads((manifest.parent / "workflow-stages" / "goldset-evaluate-no-trace" / "evaluation-report.json").read_text(encoding="utf-8"))
            self.assertEqual((no_trace_report["status"], no_trace_report["execution_evidence"]),
                ("insufficient_evidence", "missing"))

            invalid_freeze = json.loads(freeze_req.read_text(encoding="utf-8"))
            invalid_freeze.update({"stage_id": "goldset-freeze-invalid-span", "task_id": "goldset-invalid-span-task"})
            invalid_freeze_path = root / "goldset-freeze-invalid-span.json"
            invalid_freeze_path.write_text(json.dumps(invalid_freeze), encoding="utf-8")
            self.invoke(["freeze", "--request", str(invalid_freeze_path)], 0)
            invalid_freeze_dir = manifest.parent / "workflow-stages" / "goldset-freeze-invalid-span"
            invalid_blind = json.loads((invalid_freeze_dir / "blind-input.json").read_text(encoding="utf-8"))
            invalid_sample = invalid_blind["samples"][0]
            invalid_finding = {"category": invalid_sample["category"],
                "source_span": {"start": len(invalid_sample["source_text"]) + 1,
                    "end": len(invalid_sample["source_text"]) + 2, "quote": "forged"},
                "translation_span": invalid_sample["translation_span"]}
            invalid_body = {"samples": [{"sample_id": sample["sample_id"],
                "findings": [invalid_finding] if sample["sample_id"] == invalid_sample["sample_id"] else []}
                for sample in invalid_blind["samples"]]}
            invalid_result_path = root / "goldset-invalid-span-result.json"
            invalid_result_path.write_bytes(canonical_json(traced_payload(invalid_blind, invalid_body,
                "semantic_review", "invalid-span-fixture")))
            invalid_evaluate_path = root / "goldset-invalid-span-evaluate.json"
            invalid_evaluate_path.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-evaluate-invalid-span", "freeze_stage_manifest_path": str(invalid_freeze_dir / "stage-manifest.json"),
                "result_path": str(invalid_result_path), "allow_controlled_test": True}), encoding="utf-8")
            invalid_response = self.invoke(["evaluate", "--request", str(invalid_evaluate_path)], 3)
            self.assertEqual(json.loads(invalid_response.stdout)["code"], "evaluation_span_invalid")

            all_uncertain_answers = {**annotation, "answers": [
                {"sample_id": sample["sample_id"], "uncertain": True, "expected_findings": []}
                for sample in samples["samples"]]}
            all_uncertain_path = root / "all-uncertain-annotations.json"
            all_uncertain_path.write_bytes(canonical_json(all_uncertain_answers))
            all_uncertain_freeze_req = json.loads(freeze_req.read_text(encoding="utf-8"))
            all_uncertain_freeze_req.update({"stage_id": "goldset-freeze-all-uncertain",
                "annotations_path": str(all_uncertain_path), "task_id": "goldset-all-uncertain-task"})
            all_uncertain_freeze_path = root / "all-uncertain-freeze.json"
            all_uncertain_freeze_path.write_text(json.dumps(all_uncertain_freeze_req), encoding="utf-8")
            self.invoke(["freeze", "--request", str(all_uncertain_freeze_path)], 0)
            all_uncertain_dir = manifest.parent / "workflow-stages" / "goldset-freeze-all-uncertain"
            all_uncertain_blind = json.loads((all_uncertain_dir / "blind-input.json").read_text(encoding="utf-8"))
            all_uncertain_body = {"samples": [{"sample_id": sample["sample_id"], "findings": []}
                for sample in all_uncertain_blind["samples"]]}
            all_uncertain_result = traced_payload(all_uncertain_blind, all_uncertain_body,
                "semantic_review", "all-uncertain-fixture")
            all_uncertain_result_path = root / "all-uncertain-result.json"
            all_uncertain_result_path.write_bytes(canonical_json(all_uncertain_result))
            all_uncertain_eval_path = root / "all-uncertain-evaluate.json"
            all_uncertain_eval_path.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "goldset-evaluate-all-uncertain", "freeze_stage_manifest_path": str(all_uncertain_dir / "stage-manifest.json"),
                "result_path": str(all_uncertain_result_path), "allow_controlled_test": True}), encoding="utf-8")
            all_uncertain_response = self.invoke(["evaluate", "--request", str(all_uncertain_eval_path)], 2)
            self.assertEqual(json.loads(all_uncertain_response.stdout)["code"], "insufficient_evidence")
            all_uncertain_report = json.loads((manifest.parent / "workflow-stages" / "goldset-evaluate-all-uncertain" / "evaluation-report.json").read_text(encoding="utf-8"))
            self.assertEqual((all_uncertain_report["status"], all_uncertain_report["execution_evidence"], all_uncertain_report["evaluable_sample_count"]),
                ("insufficient_evidence", "bound", 0))
            replay_eval = json.loads(evaluation_req.read_text(encoding="utf-8"))
            replay_eval["stage_id"] = "goldset-evaluate-replay"
            replay_eval_path = root / "goldset-evaluate-replay.json"
            replay_eval_path.write_text(json.dumps(replay_eval), encoding="utf-8")
            replay_run = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "evaluate", "--request", str(replay_eval_path)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(replay_run.returncode, 4, replay_run.stdout + replay_run.stderr)

            # Re-sign a forged result, its raw trace, and its committed evaluation input.
            # Typed reconstruction must reject semantic span forgery even when all file hashes agree.
            import copy
            from goldset import load_goldset_stage
            from workflow_contract import WorkflowError, workflow_stage_sha256
            valid_result = json.loads(result_path.read_text(encoding="utf-8"))
            forged_result = copy.deepcopy(valid_result)
            forged_sample = blind["samples"][0]
            forged_result["result"]["samples"][0]["findings"] = [{
                "category": forged_sample["category"],
                "source_span": {"start": len(forged_sample["source_text"]) + 2,
                    "end": len(forged_sample["source_text"]) + 3, "quote": "x"},
                "translation_span": forged_sample["translation_span"]}]
            forged_ref = forged_result["evidence_refs"][0]
            forged_trace_path = Path(forged_ref["path"])
            forged_trace = json.loads(forged_trace_path.read_text(encoding="utf-8"))
            forged_trace["result_content_sha256"] = hashlib.sha256(
                canonical_json(forged_result["result"])).hexdigest()
            forged_raw_path = Path(forged_trace["raw_record"]["path"])
            forged_raw = json.loads(forged_raw_path.read_text(encoding="utf-8"))
            forged_raw["result_content_sha256"] = forged_trace["result_content_sha256"]
            forged_raw_path.write_bytes(canonical_json(forged_raw))
            forged_trace["raw_record"]["sha256"] = hashlib.sha256(forged_raw_path.read_bytes()).hexdigest()
            forged_trace_path.write_bytes(canonical_json(forged_trace))
            forged_ref["sha256"] = hashlib.sha256(forged_trace_path.read_bytes()).hexdigest()
            forged_result_path = root / "goldset-resigned-invalid-span-result.json"
            forged_result_path.write_bytes(canonical_json(forged_result))
            evaluation_stage_path = manifest.parent / "workflow-stages" / "goldset-evaluate" / "stage-manifest.json"
            evaluation_stage = json.loads(evaluation_stage_path.read_text(encoding="utf-8"))
            result_input = next(item for item in evaluation_stage["inputs"] if item["role"] == "result")
            result_input["path"] = str(forged_result_path.resolve())
            result_input["sha256"] = hashlib.sha256(forged_result_path.read_bytes()).hexdigest()
            evaluation_stage["manifest_sha256"] = workflow_stage_sha256(evaluation_stage)
            evaluation_stage_path.write_bytes(canonical_json(evaluation_stage))
            with self.assertRaises(WorkflowError) as caught:
                load_goldset_stage(evaluation_stage_path, allow_controlled_test=True)
            self.assertEqual(caught.exception.code, "evaluation_span_invalid")
