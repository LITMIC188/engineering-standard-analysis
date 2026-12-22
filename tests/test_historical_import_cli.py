"""Public historical batch import CLI behavior."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
IMPORTER = ROOT / "scripts" / "historical_import.py"


class HistoricalImportCliTests(unittest.TestCase):
    def invoke(self, request_path: Path, expected: int) -> tuple[subprocess.CompletedProcess[str], dict]:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
        result = subprocess.run([sys.executable, "-X", "utf8", str(IMPORTER), "import", "--request",
                                 str(request_path)], cwd=ROOT, capture_output=True, text=True,
                                encoding="utf-8", env=env, check=False)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result, json.loads(result.stdout)

    def test_missing_registered_job_is_rejected_with_a_structured_result(self) -> None:
        """Historical evidence cannot be attached without a ready registered job."""
        fixture = ROOT / "tests" / "fixtures" / "historical-import-missing.json"
        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory).resolve()
            request = json.loads(fixture.read_text(encoding="utf-8"))
            for key in ("manifest_path", "batch_path", "mapping_path"):
                request[key] = str(temporary / Path(request[key]).name)
            request_path = temporary / "request.json"
            request_path.write_text(json.dumps(request), encoding="utf-8")
            _, response = self.invoke(request_path, 3)
        self.assertEqual(response["status"], "rejected")
        self.assertEqual(response["code"], "path_missing")

    def test_aggregate_batch_statuses_remain_separate_and_open_facts_are_preserved(self) -> None:
        from tests.test_job_preflight_cli import JobPreflightCliTests

        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            root = Path(directory)
            _, jobs, preflight_request, _ = JobPreflightCliTests().prepare(root)
            registered = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"),
                "register", "--request", str(preflight_request)], cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", check=False)
            self.assertEqual(registered.returncode, 0, registered.stdout + registered.stderr)
            manifest_path = jobs / "JOB-001" / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

            evidence = root / "historical-evidence.json"
            evidence.write_text('{"capture":"fixture"}', encoding="utf-8")
            evidence_hash = hashlib.sha256(evidence.read_bytes()).hexdigest()
            source_pdf = Path(manifest["source_pdf"])
            source_hash = hashlib.sha256(source_pdf.read_bytes()).hexdigest()
            batch = {
                "schema_version": "1.0", "batch_id": "batch-05-08", "standard_id": manifest["standard_id"],
                "edition": manifest["edition"], "source_sha256": source_hash,
                "source_evidence": {"path": str(source_pdf), "sha256": source_hash},
                "counts": {"translation_blocks": 760, "requirements": 283},
                "batch_acceptance": {"status": "accepted", "evidence": [{"path": str(evidence), "sha256": evidence_hash}]},
                "machine_check": {"status": "passed", "evidence": []},
                "open_facts": [
                    {"fact_id": "OPEN-KEEP", "text": "Original issue remains open.", "evidence": {"path": str(evidence), "sha256": evidence_hash}},
                    {"fact_id": "OPEN-RESOLVE", "text": "Resolution needs later evidence.", "evidence": {"path": str(evidence), "sha256": evidence_hash}},
                    {"fact_id": "OPEN-CLOSED", "text": "A later record closes this fact.", "evidence": {"path": str(evidence), "sha256": evidence_hash}},
                ],
                "professional_review": {"status": "signed", "evidence": []},
            }
            mapping = {"schema_version": "1.0", "batch_id": "batch-05-08", "open_fact_mappings": [
                {"fact_id": "OPEN-KEEP", "disposition": "retain_open", "follow_up_evidence": []},
                {"fact_id": "OPEN-RESOLVE", "disposition": "resolved_by_follow_up", "follow_up_evidence": [
                    {"path": str(root / "not-yet-provided.json"), "sha256": "b" * 64}]},
                {"fact_id": "OPEN-CLOSED", "disposition": "resolved_by_follow_up", "follow_up_evidence": [
                    {"path": str(evidence), "sha256": evidence_hash}]},
            ]}
            batch_path, mapping_path = root / "batch.json", root / "mapping.json"
            batch_path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
            mapping_path.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")
            duplicate_batch = copy.deepcopy(batch)
            duplicate_batch["machine_check"] = {"status": "passed", "evidence": [{"path": str(evidence), "sha256": evidence_hash}]}
            duplicate_batch["professional_review"] = {"status": "not_signed", "evidence": []}
            duplicate_batch["open_facts"] = [
                {"fact_id": "OPEN-DUP", "text": "First distinct open fact.", "evidence": {"path": str(evidence), "sha256": evidence_hash}},
                {"fact_id": "OPEN-DUP", "text": "Second distinct open fact.", "evidence": {"path": str(evidence), "sha256": evidence_hash}},
            ]
            duplicate_mapping = {"schema_version": "1.0", "batch_id": "batch-05-08", "open_fact_mappings": [
                {"fact_id": "OPEN-DUP", "disposition": "resolved_by_follow_up", "follow_up_evidence": [
                    {"path": str(evidence), "sha256": evidence_hash}]},
            ]}
            duplicate_batch_path, duplicate_mapping_path = root / "duplicate-batch.json", root / "duplicate-mapping.json"
            duplicate_batch_path.write_text(json.dumps(duplicate_batch, ensure_ascii=False), encoding="utf-8")
            duplicate_mapping_path.write_text(json.dumps(duplicate_mapping, ensure_ascii=False), encoding="utf-8")
            duplicate_request = {"schema_version": "1.0", "manifest_path": str(manifest_path), "stage_id": "history-duplicate",
                "batch_path": str(duplicate_batch_path), "mapping_path": str(duplicate_mapping_path), "source_sha256": source_hash,
                "input_kind": "synthetic", "evidence_kind": "test_only", "allow_controlled_test": True}
            duplicate_request_path = root / "duplicate-request.json"
            duplicate_request_path.write_text(json.dumps(duplicate_request, ensure_ascii=False), encoding="utf-8")
            _, duplicate_result = self.invoke(duplicate_request_path, 3)
            self.assertEqual(duplicate_result["status"], "rejected")
            self.assertEqual(duplicate_result["code"], "duplicate_fact_id")
            self.assertFalse((manifest_path.parent / "workflow-stages" / "history-duplicate").exists())

            request = {"schema_version": "1.0", "manifest_path": str(manifest_path), "stage_id": "history-001",
                "batch_path": str(batch_path), "mapping_path": str(mapping_path), "source_sha256": source_hash,
                "input_kind": "synthetic", "evidence_kind": "test_only", "allow_controlled_test": True}
            request_path = root / "history-request.json"
            request_path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
            raw_before = hashlib.sha256(batch_path.read_bytes()).hexdigest()

            invalid_request = dict(request, source_sha256="c" * 64)
            invalid_request_path = root / "wrong-source-request.json"
            invalid_request_path.write_text(json.dumps(invalid_request), encoding="utf-8")
            _, wrong_source = self.invoke(invalid_request_path, 3)
            self.assertEqual(wrong_source["code"], "source_identity_mismatch")
            self.assertFalse((manifest_path.parent / "workflow-stages" / "history-001").exists())

            _, imported = self.invoke(request_path, 2)
            self.assertEqual(imported["code"], "historical_evidence_unresolved")
            stage = manifest_path.parent / "workflow-stages" / "history-001"
            acceptance = json.loads((stage / "batch-acceptance.json").read_text(encoding="utf-8"))
            status_map = json.loads((stage / "status-map.json").read_text(encoding="utf-8"))
            unresolved = json.loads((stage / "unresolved.json").read_text(encoding="utf-8"))
            self.assertEqual(acceptance["counts"], {"translation_blocks": 760, "requirements": 283})
            self.assertEqual(acceptance["status"], "accepted")
            self.assertTrue(acceptance["test_only"])
            self.assertEqual(status_map["input_kind"], "synthetic")
            self.assertEqual(status_map["evidence_kind"], "test_only")
            self.assertTrue(status_map["test_only"])
            self.assertTrue(unresolved["test_only"])
            self.assertEqual(status_map["machine_check"]["claimed_status"], "passed")
            self.assertEqual(status_map["machine_check"]["status"], "pending")
            self.assertEqual(status_map["professional_review"]["claimed_status"], "signed")
            self.assertEqual(status_map["professional_review"]["status"], "not_signed")
            self.assertEqual([fact["fact_id"] for fact in status_map["open_facts"]], ["OPEN-KEEP", "OPEN-RESOLVE", "OPEN-CLOSED"])
            unresolved_resolution = next(fact for fact in status_map["open_facts"] if fact["fact_id"] == "OPEN-RESOLVE")
            self.assertEqual(unresolved_resolution["mapping_status"], "unmapped")
            resolved_fact = next(fact for fact in status_map["open_facts"] if fact["fact_id"] == "OPEN-CLOSED")
            self.assertEqual(resolved_fact["mapping_status"], "resolved_by_follow_up")
            self.assertEqual(resolved_fact["follow_up_evidence"][0]["sha256"], evidence_hash)
            self.assertEqual(unresolved["unresolved_facts"], ["OPEN-KEEP", "OPEN-RESOLVE"])
            self.assertTrue(unresolved["mapping_conflicts"])
            self.assertIn("machine_check:positive_status_without_verified_evidence", unresolved["evidence_gaps"])
            self.assertIn("professional_review:positive_status_without_verified_evidence", unresolved["evidence_gaps"])
            self.assertTrue(unresolved["missing_evidence"])
            self.assertIn("OPEN-KEEP", [fact["fact_id"] for fact in status_map["open_facts"]])
            self.assertEqual(hashlib.sha256(batch_path.read_bytes()).hexdigest(), raw_before)
            import jsonschema
            for schema_name, artifact_name in (
                ("historical_batch_acceptance", "batch-acceptance.json"),
                ("historical_status_map", "status-map.json"),
                ("historical_unresolved", "unresolved.json"),
                ("workflow_stage_manifest", "stage-manifest.json"),
            ):
                schema = json.loads((ROOT / "schemas" / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
                artifact = json.loads((stage / artifact_name).read_text(encoding="utf-8"))
                jsonschema.Draft202012Validator(schema).validate(artifact)
            _, repeated = self.invoke(request_path, 2)
            self.assertEqual(repeated["code"], "idempotent")


if __name__ == "__main__":
    unittest.main()
