"""Quality recheck accepts only recomputed source revisions based on the paused stage."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from tests import test_quality_control_cli as qc
sys.path.insert(0, str(qc.ROOT / "scripts"))


class SourceRevisionQualityCliTests(unittest.TestCase):
    def paused_source_fixture(self, root: Path) -> tuple[Path, Path, dict]:
        from tests.test_job_preflight_cli import JobPreflightCliTests
        from tests.test_source_text_cli import SourceTextCliTests, preface_then_chapters_pdf
        from tests.test_source_review_cli import SourceReviewCliTests
        from tests.test_sampling_cli import SamplingCliTests

        _, _, preflight_request, _ = JobPreflightCliTests().prepare(root)
        source = root / "inputs" / "source.pdf"
        preface_then_chapters_pdf(source)
        registration = qc.subprocess.run([qc.sys.executable, "-X", "utf8",
            str(qc.ROOT / "scripts" / "job_preflight.py"), "register", "--request", str(preflight_request)],
            cwd=qc.ROOT, capture_output=True, text=True, encoding="utf-8", env=qc.os.environ.copy())
        self.assertEqual(registration.returncode, 0, registration.stdout + registration.stderr)
        manifest = root / "jobs" / "JOB-001" / "manifest.json"
        source_request = root / "source-text.json"
        source_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
            "stage_id": "revision-qc-base", "source_lang": "en", "input_kind": "synthetic"}), encoding="utf-8")
        SourceTextCliTests().invoke(source_request)
        base = manifest.parent / "source-stages" / "revision-qc-base" / "stage-manifest.json"
        candidate = json.loads((base.parent / "candidates.json").read_text(encoding="utf-8"))
        review_helper = SourceReviewCliTests()
        inventory = review_helper.make_inventory(candidate["source"]["sha256"], candidate)
        for name, domain in inventory["domains"].items():
            if name not in {"pages", "chapters"}:
                domain.update(status="empty", items=[])
        risk_map = {"schema_version": "1.0", "source_sha256": candidate["source"]["sha256"],
            "blocks": [{"block_id": block["block_id"], "risk_tier": "ordinary", "rationale": "synthetic QC fixture"}
                for block in candidate["blocks"]]}
        _, review_dir = review_helper.run_review(root, "revision-qc-review", manifest, base, candidate,
            expected=inventory, risk_map=risk_map)
        _, sample_dir = SamplingCliTests().invoke(root, manifest, base, review_dir / "stage-manifest.json",
            "revision-qc-sampling", stage_kind="source")
        plan = json.loads((sample_dir / "sampling-plan.json").read_text(encoding="utf-8"))
        evidence = root / "synthetic-quality-evidence.txt"
        evidence.write_text("Synthetic source number pause.", encoding="utf-8")
        event = {"schema_version": "1.0", "manifest_path": str(manifest), "event_id": "event-1",
            "stage_kind": "source", "phase_revision": json.loads(base.read_text(encoding="utf-8"))["manifest_sha256"],
            "population_sha256": plan["population_sha256"],
            "sampling_plan_sha256": hashlib.sha256((sample_dir / "sampling-plan.json").read_bytes()).hexdigest(),
            "sampling_stage_manifest_path": str(sample_dir / "stage-manifest.json"),
            "target_stage_manifest_path": str(base), "item_id": plan["union_ids"][0], "defect_type": "number",
            "evidence": {"path": str(evidence), "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()},
            "actor": "synthetic-test-actor", "occurred_at": "2026-10-23T00:00:00Z", "evidence_kind": "test_only"}
        record_request = root / "quality-record.json"
        record_request.write_text(json.dumps(event), encoding="utf-8")
        invoke = qc.QualityControlCliTests().invoke
        invoke(qc.CLI, ["record", "--request", str(record_request)], 0)
        return manifest, base, candidate

    def test_revision_candidate_is_admitted_by_public_recheck_cli(self) -> None:
        """A verified source_revision based on the active pause target is a valid recheck candidate."""
        temp_root = Path(os.environ["LOCALAPPDATA"]) / "Temp" if os.environ.get("LOCALAPPDATA") else Path(tempfile.gettempdir())
        with tempfile.TemporaryDirectory(dir=temp_root) as directory:
            root = Path(directory)
            manifest, base_path, candidate = self.paused_source_fixture(root)
            invoke = qc.QualityControlCliTests().invoke
            image_path = root / "synthetic-confirmation.png"
            image_path.write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII="))
            def import_revision(stage_id: str, base: Path, base_candidates: dict) -> Path:
                old = next(block for block in base_candidates["blocks"] if block["source"]["pdf_page"] == 1)
                clause_id = old.get("clause_id") or "1"
                base_hash = hashlib.sha256(base.read_bytes()).hexdigest()
                question = {"question_id": f"SYNTHETIC-SOURCE-QC-{stage_id}", "test_only": True,
                    "source_sha256": base_candidates["source"]["sha256"], "standard_id": base_candidates["standard_id"],
                    "edition": base_candidates["edition"], "pdf_page": 1, "clause_id": clause_id,
                    "base_stage_manifest_sha256": base_hash, "raw_text": old["original_text"],
                    "image_transcription_draft": f"{clause_id} Synthetic corrected clause 5 ℃.",
                    "image_path": str(image_path), "image_sha256": hashlib.sha256(image_path.read_bytes()).hexdigest(),
                    "options": [{"choice": "1", "proposed_decision": {"source_character_error_confirmed": True}}],
                    "actual_user_reply": None}
                question_path = root / f"{stage_id}-question.json"
                question_path.write_text(json.dumps(question), encoding="utf-8")
                response_path = root / f"{stage_id}-response.json"
                response = {"question_id": question["question_id"],
                    "question_sha256": hashlib.sha256(question_path.read_bytes()).hexdigest(), "actual_user_reply": "1",
                    "accepted_decision": question["options"][0]["proposed_decision"], "human_confirmed": False,
                    "test_only": True, "reviewer_id": "synthetic-fixture"}
                response_path.write_text(json.dumps(response), encoding="utf-8")
                correction = {"correction_id": f"synthetic-correction-{stage_id}", "operation": "replace",
                    "clause_id": clause_id, "pdf_page": 1,
                    "original_blocks": [{"block_id": old["block_id"],
                        "text_sha256": hashlib.sha256(old["original_text"].encode("utf-8")).hexdigest()}],
                    "replacement_text": question["image_transcription_draft"],
                    "confirmation": {"question_path": str(question_path),
                        "question_sha256": hashlib.sha256(question_path.read_bytes()).hexdigest(),
                        "response_path": str(response_path), "response_sha256": hashlib.sha256(response_path.read_bytes()).hexdigest()}}
                packet_path = root / f"{stage_id}-corrections.json"
                packet_path.write_text(json.dumps({"schema_version": "1.0", "source_sha256": base_candidates["source"]["sha256"],
                    "base_stage_manifest_sha256": base_hash, "test_only": True, "corrections": [correction]}), encoding="utf-8")
                request = {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
                    "base_stage_manifest_path": str(base), "corrections_path": str(packet_path),
                    "allow_controlled_test": True}
                request_path = root / f"{stage_id}-import-request.json"
                request_path.write_text(json.dumps(request), encoding="utf-8")
                result = qc.subprocess.run([qc.sys.executable, "-X", "utf8",
                    str(qc.ROOT / "scripts" / "source_revision.py"), "import", "--request", str(request_path)],
                    cwd=qc.ROOT, capture_output=True, text=True, encoding="utf-8", env=qc.os.environ.copy())
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return base.parent.parent / stage_id / "stage-manifest.json"

            stage_path = import_revision("qc-source-revision", base_path, candidate)
            revised_candidates = json.loads((stage_path.parent / "candidates.json").read_text(encoding="utf-8"))
            wrong_base_revision = import_revision("qc-wrong-base-revision", stage_path, revised_candidates)
            recheck = root / "revision-recheck.json"
            recheck.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "revision-quality-recheck", "stage_kind": "source",
                "pause_event_ids": ["event-1"], "revision_candidate_path": str(stage_path),
                "allow_controlled_test": True}), encoding="utf-8")
            checked = invoke(qc.CLI, ["recheck", "--request", str(recheck)], 2)
            self.assertEqual(checked["code"], "recheck_requires_review")
            from workflow_contract import validate_workflow_stage
            checked_stage = validate_workflow_stage(Path(checked["stage_manifest"]), expected_stage_type="quality_recheck",
                allow_controlled_test=True)
            report = json.loads(checked_stage["output_paths"]["recheck-report.json"].read_text(encoding="utf-8"))
            human_review = json.loads(checked_stage["output_paths"]["required-human-review.json"].read_text(encoding="utf-8"))
            self.assertEqual(human_review["required_item_ids"], report["population_ids"])
            self.assertTrue(report["accepted_revision"]["test_only"])
            self.assertEqual(report["accepted_revision"]["evidence_kind"], "test_only")
            rules = json.loads(checked_stage["output_paths"]["rules-manifest.json"].read_text(encoding="utf-8"))
            self.assertIn("source_revision", {item["name"] for item in rules["components"]})

            wrong_base_request = root / "wrong-base-recheck.json"
            wrong_base_request.write_text(json.dumps({**json.loads(recheck.read_text(encoding="utf-8")),
                "stage_id": "wrong-base-quality-recheck", "revision_candidate_path": str(wrong_base_revision)}), encoding="utf-8")
            rejected_base = invoke(qc.CLI, ["recheck", "--request", str(wrong_base_request)], 3)
            self.assertEqual(rejected_base["code"], "revision_scope_mismatch")

            actual_gate_request = root / "test-only-as-actual-recheck.json"
            actual_gate_request.write_text(json.dumps({**json.loads(recheck.read_text(encoding="utf-8")),
                "stage_id": "test-only-as-actual-recheck", "allow_controlled_test": False}), encoding="utf-8")
            rejected_test_lineage = invoke(qc.CLI, ["recheck", "--request", str(actual_gate_request)], 3)
            self.assertEqual(rejected_test_lineage["code"], "controlled_test_forbidden")

            candidate_path = stage_path.parent / "candidates.json"
            candidate_doc = json.loads(candidate_path.read_text(encoding="utf-8"))
            candidate_doc["blocks"][0]["original_text"] += " forged"
            candidate_path.write_text(json.dumps(candidate_doc), encoding="utf-8")
            tampered_request = root / "tampered-revision-recheck.json"
            tampered_request.write_text(json.dumps({**json.loads(recheck.read_text(encoding="utf-8")),
                "stage_id": "tampered-revision-recheck"}), encoding="utf-8")
            rejected_tamper = invoke(qc.CLI, ["recheck", "--request", str(tampered_request)], 3)
            self.assertIn(rejected_tamper["code"], {
                "revision_recomputation_mismatch", "output_hash_mismatch", "request_or_filesystem_error"})


if __name__ == "__main__":
    unittest.main()
