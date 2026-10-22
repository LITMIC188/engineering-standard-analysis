"""Public CLI contract for source coverage and difference review cards."""

from __future__ import annotations

import hashlib
import importlib.util
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "source_review.py"
DOMAINS = ("pages", "chapters", "normative_annexes", "tables", "figures", "references")
FIXTURE_SPEC = importlib.util.spec_from_file_location("source_text_fixtures", ROOT / "tests" / "test_source_text_cli.py")
assert FIXTURE_SPEC is not None and FIXTURE_SPEC.loader is not None
text_fixture = importlib.util.module_from_spec(FIXTURE_SPEC)
FIXTURE_SPEC.loader.exec_module(text_fixture)
JOB_FIXTURE_SPEC = importlib.util.spec_from_file_location("job_preflight_fixtures", ROOT / "tests" / "test_job_preflight_cli.py")
assert JOB_FIXTURE_SPEC is not None and JOB_FIXTURE_SPEC.loader is not None
job_fixture = importlib.util.module_from_spec(JOB_FIXTURE_SPEC)
JOB_FIXTURE_SPEC.loader.exec_module(job_fixture)
OCR_FIXTURE_SPEC = importlib.util.spec_from_file_location("source_ocr_fixtures", ROOT / "tests" / "test_source_ocr_cli.py")
assert OCR_FIXTURE_SPEC is not None and OCR_FIXTURE_SPEC.loader is not None
ocr_fixture = importlib.util.module_from_spec(OCR_FIXTURE_SPEC)
OCR_FIXTURE_SPEC.loader.exec_module(ocr_fixture)


class SourceReviewCliTests(unittest.TestCase):
    def rewrite_stage_outputs(self, stage_manifest: Path, *, drop: str | None = None) -> None:
        stage = stage_manifest.parent
        record = json.loads(stage_manifest.read_text(encoding="utf-8"))
        if drop is not None:
            record["outputs"] = [item for item in record["outputs"] if item["path"] != drop]
        for item in record["outputs"]:
            output_path = stage / item["path"]
            item["sha256"] = hashlib.sha256(output_path.read_bytes()).hexdigest()
        payload = {key: value for key, value in record.items() if key != "manifest_sha256"}
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        record["manifest_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        stage_manifest.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")

    def candidate_stage(self, root: Path, *, input_kind: str = "synthetic") -> tuple[Path, Path, Path, dict]:
        helper = text_fixture.SourceTextCliTests()
        source, jobs, _, stage, _ = helper.prepare_stage(root)
        source_request = root / "source-request.json"
        source_request.write_text(json.dumps({
            "schema_version": "1.0", "manifest_path": str(jobs / "JOB-001" / "manifest.json"),
            "stage_id": "text-001", "source_lang": "en", "input_kind": input_kind,
        }), encoding="utf-8")
        helper.invoke(source_request)
        candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
        return jobs / "JOB-001" / "manifest.json", stage / "stage-manifest.json", source, candidates

    def mixed_image_candidate_stage(self, root: Path) -> tuple[Path, Path, dict]:
        source, jobs, preflight_request, _ = job_fixture.JobPreflightCliTests().prepare(root)
        text_fixture.mixed_image_text_pdf(source)
        registration = subprocess.run(
            [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"), "register", "--request", str(preflight_request)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(registration.returncode, 0, registration.stdout + registration.stderr)
        request = root / "mixed-image-source-request.json"
        request.write_text(json.dumps({
            "schema_version": "1.0", "manifest_path": str(jobs / "JOB-001" / "manifest.json"),
            "stage_id": "mixed-image-text", "source_lang": "en", "input_kind": "synthetic",
        }), encoding="utf-8")
        text_fixture.SourceTextCliTests().invoke(request)
        stage = jobs / "JOB-001" / "source-stages" / "mixed-image-text"
        candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
        return jobs / "JOB-001" / "manifest.json", stage / "stage-manifest.json", candidates

    def make_inventory(self, source_hash: str, candidates: dict, *, omit_annex: bool = False, explicit_empty: bool = False) -> dict:
        domains = {}
        for name in DOMAINS:
            items = []
            if name == "pages":
                items = [{"item_id": "I-" + hashlib.sha256(f"expected-page-{page['pdf_page']}".encode("utf-8")).hexdigest()[:20], "kind": name, "label": f"Page {page['pdf_page']}",
                          "source": {"sha256": source_hash, "pdf_page": page["pdf_page"], "block_ids": page["block_ids"]},
                          "status": "candidate", "evidence_refs": [f"page:{page['pdf_page']}"]} for page in candidates["pages"]]
            if name == "normative_annexes" and not omit_annex:
                items = [{"item_id": "I-" + hashlib.sha256(b"expected-annex-a").hexdigest()[:20], "kind": name, "label": "Annex A normative",
                          "source": {"sha256": source_hash, "pdf_page": 1, "block_ids": [candidates["blocks"][0]["block_id"]]},
                          "status": "candidate", "evidence_refs": ["annex:A"]}]
            domains[name] = {"status": "empty" if explicit_empty and not items else "candidate", "items": items}
        return {"schema_version": "1.0", "job_id": candidates["job_id"], "input_identity": candidates["input_identity"],
                "standard_id": candidates["standard_id"], "edition": candidates["edition"], "source_sha256": source_hash,
                "domains": domains}

    def run_review(self, root: Path, stage_id: str, manifest: Path, candidate_manifest: Path, candidate: dict,
                   *, expected: dict | None = None, second: Path | None = None, risk_map: dict | None = None,
                   exit_code: int = 0) -> tuple[dict, Path]:
        expected_path = root / "expected.json"
        expected_path.write_text(json.dumps(expected or self.make_inventory(candidate["source"]["sha256"], candidate)), encoding="utf-8")
        request = {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
                   "candidate_stage_manifest_path": str(candidate_manifest), "expected_inventory_path": str(expected_path)}
        if second:
            request["second_candidate_stage_manifest_path"] = str(second)
        if risk_map is not None:
            risk_path = root / "risk-map.json"
            risk_path.write_text(json.dumps(risk_map), encoding="utf-8")
            request["risk_map_path"] = str(risk_path)
        req_path = root / f"{stage_id}-request.json"
        req_path.write_text(json.dumps(request), encoding="utf-8")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "scripts") + os.pathsep + env.get("PYTHONPATH", "")
        result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "--request", str(req_path)], cwd=ROOT,
                                capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        return payload, manifest.parent / "source-stages" / stage_id

    def controlled_candidate_stage(self, candidate_manifest: Path, stage_id: str, texts: list[str], *,
                                   omit_last_page: bool = False, split_first_block: bool = False,
                                   input_kind: str | None = None) -> Path:
        source_stage = candidate_manifest.parent
        target = source_stage.parent / stage_id
        shutil.copytree(source_stage, target)
        candidate_path = target / "candidates.json"
        candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
        candidate["producer"]["execution_kind"] = "controlled_test"
        if input_kind is not None:
            candidate["input_kind"] = input_kind
        for block, text in zip(candidate["blocks"], texts):
            block["original_text"] = text
        if split_first_block:
            original = candidate["blocks"][0]
            lines = [line for line in original["original_text"].splitlines() if line.strip()]
            original["original_text"] = lines[0]
            second = json.loads(json.dumps(original))
            second["block_id"] = "B-" + hashlib.sha256((original["block_id"] + "-split").encode("utf-8")).hexdigest()[:20]
            second["read_order"] = 2
            second["original_text"] = "\n".join(lines[1:])
            candidate["blocks"].append(second)
            for page in candidate["pages"]:
                if page["pdf_page"] == original["source"]["pdf_page"]:
                    page["block_ids"].append(second["block_id"])
        if omit_last_page:
            missing_page = max(page["pdf_page"] for page in candidate["pages"])
            candidate["pages"] = [page for page in candidate["pages"] if page["pdf_page"] != missing_page]
            candidate["blocks"] = [block for block in candidate["blocks"] if block["source"]["pdf_page"] != missing_page]
        candidate_path.write_text(json.dumps(candidate, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        stage_manifest_path = target / "stage-manifest.json"
        stage_record = json.loads(stage_manifest_path.read_text(encoding="utf-8"))
        stage_record["stage_id"] = stage_id
        for output in stage_record["outputs"]:
            output_path = target / output["path"]
            output["sha256"] = hashlib.sha256(output_path.read_bytes()).hexdigest()
        payload = {key: value for key, value in stage_record.items() if key != "manifest_sha256"}
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        stage_record["manifest_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        stage_manifest_path.write_text(json.dumps(stage_record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        return stage_manifest_path

    def test_review_rejects_mixed_user_and_synthetic_candidate_contexts(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root, input_kind="user_provided")
            second_manifest = self.controlled_candidate_stage(candidate_manifest, "controlled-synthetic", [], input_kind="synthetic")
            response, stage = self.run_review(root, "review-mixed-input-kind", manifest, candidate_manifest, candidate,
                                              second=second_manifest, exit_code=2)
            self.assertEqual(response["code"], "candidate_input_kind_mismatch")
            self.assertFalse((stage / "stage-manifest.json").exists())

    def test_missing_expected_normative_annex_creates_located_open_card(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate)
            _, stage = self.run_review(root, "review-001", manifest, candidate_manifest, candidate, expected=expected)
            report = json.loads((stage / "coverage-report.json").read_text(encoding="utf-8"))
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))
            self.assertEqual(report["source_sha256"], candidate["source"]["sha256"])
            self.assertTrue(any(card["category"] == "missing_expected_item" and card["status"] == "open" for card in cards["cards"]))
            self.assertIn("normative_annexes", (stage / "preview.md").read_text(encoding="utf-8"))
            import jsonschema
            for schema_name, data_path in (("source_review_request", root / "review-001-request.json"),
                                           ("source_expected_inventory", root / "expected.json"),
                                           ("source_coverage_report", stage / "coverage-report.json"),
                                           ("source_review_cards", stage / "cards.json"),
                                           ("source_stage_manifest", stage / "stage-manifest.json")):
                schema = json.loads((ROOT / "schemas" / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
                jsonschema.validate(json.loads(data_path.read_text(encoding="utf-8")), schema)

    def test_unread_image_region_warning_becomes_a_page_and_block_located_open_card(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, candidate = self.mixed_image_candidate_stage(root)
            self.assertIn("image_region_present_unread", candidate["pages"][0]["warnings"])
            _, stage = self.run_review(root, "review-mixed-image", manifest, candidate_manifest, candidate)
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))["cards"]
            card = next(card for card in cards if card["category"] == "image_region_unread")
            self.assertEqual(card["status"], "open")
            self.assertEqual(card["source_locations"][0]["pdf_page"], 1)
            self.assertEqual(card["affected_block_ids"], [candidate["blocks"][0]["block_id"]])

    def test_missing_raw_artifact_cannot_be_hidden_from_candidate_stage(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            raw = candidate_manifest.parent / "raw" / "extraction.json"
            raw.unlink()
            self.rewrite_stage_outputs(candidate_manifest, drop="raw/extraction.json")
            response, _ = self.run_review(root, "review-missing-raw", manifest, candidate_manifest, candidate, exit_code=4)
            self.assertEqual(response["code"], "stage_conflict")

    def test_candidate_schema_version_is_validated_through_public_cli(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            candidate_manifest = self.controlled_candidate_stage(candidate_manifest, "controlled-observed-item", [])
            candidate_path = candidate_manifest.parent / "candidates.json"
            value = json.loads(candidate_path.read_text(encoding="utf-8"))
            value["schema_version"] = "9.9"
            candidate_path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            self.rewrite_stage_outputs(candidate_manifest)
            response, _ = self.run_review(root, "review-invalid-candidate-schema", manifest, candidate_manifest, candidate, exit_code=3)
            self.assertEqual(response["code"], "candidate_schema_invalid")

        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            candidate_path = candidate_manifest.parent / "candidates.json"
            value = json.loads(candidate_path.read_text(encoding="utf-8"))
            value["producer"]["component_version"] = ""
            candidate_path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            self.rewrite_stage_outputs(candidate_manifest)
            response, _ = self.run_review(root, "review-invalid-producer", manifest, candidate_manifest, candidate, exit_code=3)
            self.assertEqual(response["code"], "candidate_schema_invalid")

    def test_candidate_inventory_schema_version_is_rejected_through_public_cli(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            inventory_path = candidate_manifest.parent / "inventory.json"
            inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
            inventory["schema_version"] = "9.9"
            inventory_path.write_text(json.dumps(inventory, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            self.rewrite_stage_outputs(candidate_manifest)
            response, _ = self.run_review(root, "review-invalid-inventory-schema", manifest, candidate_manifest, candidate, exit_code=3)
            self.assertEqual(response["code"], "candidate_inventory_schema_invalid")

    def test_missing_ocr_page_image_cannot_be_hidden_from_candidate_stage(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = ocr_fixture.SourceOcrCliTests()
            _, _, request, ocr_stage, _ = helper.prepare_stage(root)
            helper.controlled_backend(root)
            helper.invoke(request)
            manifest = ocr_stage.parent.parent / "manifest.json"
            candidates = json.loads((ocr_stage / "candidates.json").read_text(encoding="utf-8"))
            image = ocr_stage / "pages" / "page-0001.png"
            image.unlink()
            self.rewrite_stage_outputs(ocr_stage / "stage-manifest.json", drop="pages/page-0001.png")
            response, _ = self.run_review(root, "review-missing-ocr-image", manifest,
                                          ocr_stage / "stage-manifest.json", candidates, exit_code=4)
            self.assertEqual(response["code"], "stage_conflict")

    def test_ocr_execution_kind_cannot_be_upgraded_without_matching_backend_run(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = ocr_fixture.SourceOcrCliTests()
            _, _, request, ocr_stage, _ = helper.prepare_stage(root)
            helper.controlled_backend(root)
            helper.invoke(request)
            manifest = ocr_stage.parent.parent / "manifest.json"
            candidate_path = ocr_stage / "candidates.json"
            candidates = json.loads(candidate_path.read_text(encoding="utf-8"))
            candidates["producer"]["execution_kind"] = "actual_local"
            candidate_path.write_text(json.dumps(candidates, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            stage_manifest = ocr_stage / "stage-manifest.json"
            self.rewrite_stage_outputs(stage_manifest)
            response, _ = self.run_review(root, "review-upgraded-ocr", manifest, stage_manifest, candidates, exit_code=3)
            self.assertEqual(response["code"], "candidate_execution_mismatch")

    def test_ocr_candidate_must_bind_each_page_image_even_with_consistent_hashes(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            helper = ocr_fixture.SourceOcrCliTests()
            _, _, request, ocr_stage, _ = helper.prepare_stage(root)
            helper.controlled_backend(root)
            helper.invoke(request)
            manifest = ocr_stage.parent.parent / "manifest.json"
            candidate_path = ocr_stage / "candidates.json"
            candidates = json.loads(candidate_path.read_text(encoding="utf-8"))
            for page in candidates["pages"]:
                page.pop("image_path")
                page.pop("image_sha256")
            candidate_path.write_text(json.dumps(candidates, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            backend_path = ocr_stage / "backend-run.json"
            backend = json.loads(backend_path.read_text(encoding="utf-8"))
            backend["output_sha256"]["candidates.json"] = hashlib.sha256(candidate_path.read_bytes()).hexdigest()
            backend_path.write_text(json.dumps(backend, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            stage_manifest = ocr_stage / "stage-manifest.json"
            self.rewrite_stage_outputs(stage_manifest)
            response, _ = self.run_review(root, "review-unbound-ocr-images", manifest, stage_manifest, candidates, exit_code=3)
            self.assertEqual(response["code"], "candidate_page_image_invalid")

    def test_candidate_inventory_discovery_cannot_be_hidden_by_empty_expected_scope(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            candidate_manifest = self.controlled_candidate_stage(candidate_manifest, "controlled-observed-item", [])
            candidate_path = candidate_manifest.parent / "candidates.json"
            inventory_path = candidate_manifest.parent / "inventory.json"
            candidates = json.loads(candidate_path.read_text(encoding="utf-8"))
            inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
            text_block = candidates["blocks"][0]
            inventory["domains"]["tables"] = {"status": "candidate_scan_only", "items": [{
                "item_id": "I-" + hashlib.sha256(b"observed-table-1").hexdigest()[:20], "kind": "tables",
                "label": "Table 1 — Limits", "source": {"file": candidate["source"]["file"], "sha256": candidate["source"]["sha256"],
                "pdf_page": text_block["source"]["pdf_page"], "block_ids": [text_block["block_id"]]},
                "status": "candidate", "evidence_refs": [f"candidate-block:{text_block['block_id']}"]}]}
            inventory_path.write_text(json.dumps(inventory, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            stage_record = json.loads(candidate_manifest.read_text(encoding="utf-8"))
            for output in stage_record["outputs"]:
                output_path = candidate_manifest.parent / output["path"]
                if output["path"] == "inventory.json":
                    output["sha256"] = hashlib.sha256(output_path.read_bytes()).hexdigest()
            self.rewrite_stage_outputs(candidate_manifest)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate, explicit_empty=True)
            _, stage = self.run_review(root, "review-discovered-table", manifest, candidate_manifest, candidate, expected=expected)
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))["cards"]
            card = next(card for card in cards if card["category"] == "observed_item_out_of_scope")
            self.assertEqual(card["source_locations"][0]["pdf_page"], text_block["source"]["pdf_page"])
            self.assertEqual(card["affected_block_ids"], [text_block["block_id"]])

    def test_same_page_object_scope_does_not_cover_a_second_table_in_the_same_block(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            candidate_manifest = self.controlled_candidate_stage(
                candidate_manifest, "controlled-two-tables", ["1 Scope\nTable 1 — Limits\nTable 2 — Values"])
            candidates = json.loads((candidate_manifest.parent / "candidates.json").read_text(encoding="utf-8"))
            inventory_path = candidate_manifest.parent / "inventory.json"
            inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
            block = candidates["blocks"][0]
            items = []
            for name in ("Table 1 — Limits", "Table 2 — Values"):
                item_id = "I-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:20]
                items.append({"item_id": item_id, "kind": "tables", "label": name,
                              "source": {"file": candidate["source"]["file"], "sha256": candidate["source"]["sha256"],
                                         "pdf_page": block["source"]["pdf_page"], "block_ids": [block["block_id"]]},
                              "status": "candidate", "evidence_refs": [f"candidate-block:{block['block_id']}"]})
            inventory["domains"]["tables"] = {"status": "candidate_scan_only", "items": items}
            inventory_path.write_text(json.dumps(inventory, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            self.rewrite_stage_outputs(candidate_manifest)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate)
            expected["domains"]["tables"] = {"status": "candidate", "items": [items[0]]}
            _, stage = self.run_review(root, "review-two-tables", manifest, candidate_manifest, candidate, expected=expected)
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))["cards"]
            card = next(card for card in cards if card["category"] == "observed_item_scope_unknown"
                        and card["actual_location"]["label"] == "Table 2 — Values")
            self.assertEqual(card["source_locations"][0]["pdf_page"], block["source"]["pdf_page"])
            self.assertEqual(card["affected_block_ids"], [block["block_id"]])

    def test_unknown_image_detection_warning_becomes_open_unknown_card(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, candidate = self.mixed_image_candidate_stage(root)
            candidate_manifest = self.controlled_candidate_stage(candidate_manifest, "controlled-image-unknown", [])
            candidate_path = candidate_manifest.parent / "candidates.json"
            value = json.loads(candidate_path.read_text(encoding="utf-8"))
            value["pages"][0]["warnings"] = ["image_region_detection_unknown"]
            candidate_path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            stage_record = json.loads(candidate_manifest.read_text(encoding="utf-8"))
            for output in stage_record["outputs"]:
                if output["path"] == "candidates.json":
                    output["sha256"] = hashlib.sha256(candidate_path.read_bytes()).hexdigest()
            self.rewrite_stage_outputs(candidate_manifest)
            _, stage = self.run_review(root, "review-image-unknown", manifest, candidate_manifest, candidate)
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))["cards"]
            card = next(card for card in cards if card["category"] == "image_detection_unknown")
            self.assertEqual(card["status"], "open")
            self.assertEqual(card["risk_tier"], "unknown")
            self.assertEqual(card["source_locations"][0]["pdf_page"], 1)

    def test_missing_domain_and_empty_scope_do_not_claim_review_complete(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate, explicit_empty=True)
            expected["domains"]["pages"] = {"status": "empty", "items": []}
            del expected["domains"]["figures"]
            _, stage = self.run_review(root, "review-unknown", manifest, candidate_manifest, candidate, expected=expected)
            report = json.loads((stage / "coverage-report.json").read_text(encoding="utf-8"))
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))
            self.assertFalse(report["review_complete"])
            self.assertTrue(any(card["category"] == "inventory_domain_unknown" and card["status"] == "open" for card in cards["cards"]))
            self.assertTrue(any(card["category"] == "empty_scope_notice" for card in cards["cards"]))

    def test_explicit_empty_domains_are_not_global_open_blocks(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate, explicit_empty=True)
            _, stage = self.run_review(root, "review-empty-scope", manifest, candidate_manifest, candidate, expected=expected)
            report = json.loads((stage / "coverage-report.json").read_text(encoding="utf-8"))
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))["cards"]
            self.assertFalse(report["review_complete"])
            self.assertTrue(any(card["status"] == "notice" for card in cards))
            self.assertFalse(any(card["category"] == "inventory_domain_unknown" for card in cards))

    def test_difference_detection_covers_numbers_units_minus_and_heading_order(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            first_text = candidate["blocks"][0]["original_text"]
            second_manifest = self.controlled_candidate_stage(
                candidate_manifest, "controlled-fixture", ["2 Test method\n1 Scope\nMaximum 13 mm\nMinimum -4 °C"]
            )
            expected = self.make_inventory(json.loads((candidate_manifest.parent / "candidates.json").read_text())["source"]["sha256"],
                                           json.loads((candidate_manifest.parent / "candidates.json").read_text()))
            _, stage = self.run_review(root, "review-diff", manifest, candidate_manifest, candidate, expected=expected,
                                       second=second_manifest)
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))
            categories = {card["category"] for card in cards["cards"]}
            self.assertTrue({"numeric_difference", "unit_difference", "minus_sign_difference", "heading_order_difference"} <= categories)
            self.assertNotEqual(first_text, "2 Test method\n1 Scope\nMaximum 13 mm\nMinimum -4 °C")

    def test_review_cards_are_stable_and_unknown_risk_is_default(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate)
            _, first = self.run_review(root, "review-a", manifest, candidate_manifest, candidate, expected=expected)
            _, second = self.run_review(root, "review-b", manifest, candidate_manifest, candidate, expected=expected)
            cards_a = json.loads((first / "cards.json").read_text(encoding="utf-8"))["cards"]
            cards_b = json.loads((second / "cards.json").read_text(encoding="utf-8"))["cards"]
            self.assertEqual([card["card_id"] for card in cards_a], [card["card_id"] for card in cards_b])
            self.assertTrue(all(card["risk_tier"] == "unknown" for card in cards_a))

    def test_review_stage_loader_recomputes_cards_and_routes_known_risk(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate)
            expected["domains"]["normative_annexes"]["items"][0]["label"] = "Annex Z normative"
            block_id = candidate["blocks"][0]["block_id"]
            risk_map = {"schema_version": "1.0", "source_sha256": candidate["source"]["sha256"],
                        "blocks": [{"block_id": block_id, "risk_tier": "ordinary", "rationale": "synthetic conflict fixture"},
                                   {"block_id": block_id, "risk_tier": "safety_critical", "rationale": "synthetic route fixture"}]}
            import jsonschema
            jsonschema.validate(risk_map, json.loads((ROOT / "schemas" / "source_risk_map.schema.json").read_text(encoding="utf-8")))
            _, stage = self.run_review(root, "review-risk", manifest, candidate_manifest, candidate,
                                       expected=expected, risk_map=risk_map)
            stage_manifest = stage / "stage-manifest.json"
            sys.path.insert(0, str(ROOT / "scripts"))
            try:
                from source_review import load_review_stage
                loaded = load_review_stage(stage_manifest)
            finally:
                sys.path.remove(str(ROOT / "scripts"))
            self.assertTrue(loaded["verified"])
            cards = loaded["cards"]["cards"]
            missing = next(card for card in cards if card["category"] == "missing_expected_item")
            self.assertEqual(missing["risk_tier"], "safety_critical")
            self.assertTrue(any(card["category"] == "risk_map_conflict" and card["status"] == "open" for card in cards))
            report_path = stage / "coverage-report.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            report["review_complete"] = True
            report_path.write_text(json.dumps(report), encoding="utf-8")
            with self.assertRaises(Exception):
                load_review_stage(stage_manifest)

    def test_risk_map_without_rationale_is_rejected_through_the_public_cli(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            block_id = candidate["blocks"][0]["block_id"]
            risk_map = {"schema_version": "1.0", "source_sha256": candidate["source"]["sha256"],
                        "blocks": [{"block_id": block_id, "risk_tier": "ordinary"}]}
            response, _ = self.run_review(root, "review-risk-invalid", manifest, candidate_manifest, candidate,
                                          risk_map=risk_map, exit_code=3)
            self.assertEqual(response["code"], "risk_map_invalid")
            wrong_version = {"schema_version": "9.9", "source_sha256": candidate["source"]["sha256"],
                             "blocks": [{"block_id": block_id, "risk_tier": "ordinary", "rationale": "version fixture"}]}
            response, _ = self.run_review(root, "review-risk-version", manifest, candidate_manifest, candidate,
                                          risk_map=wrong_version, exit_code=3)
            self.assertEqual(response["code"], "risk_map_invalid")

    def test_missing_candidate_page_is_an_open_located_card(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            missing_page_manifest = self.controlled_candidate_stage(candidate_manifest, "controlled-missing-page", [], omit_last_page=True)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate)
            _, stage = self.run_review(root, "review-missing-page", manifest, missing_page_manifest, candidate, expected=expected)
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))["cards"]
            missing = [card for card in cards if card["category"] == "candidate_page_missing"]
            self.assertTrue(missing)
            self.assertEqual(missing[0]["source_locations"][0]["pdf_page"], 3)
            self.assertEqual(missing[0]["status"], "open")

    def test_cross_page_table_requires_evidence_for_every_declared_span(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            page1_block = next(block for block in candidate["blocks"] if block["source"]["pdf_page"] == 1)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate)
            expected["domains"]["tables"] = {"status": "candidate", "items": [{
                "item_id": "I-" + hashlib.sha256(b"expected-spanning-table").hexdigest()[:20], "kind": "tables", "label": "Table 1 — Limits",
                "source": {"sha256": candidate["source"]["sha256"], "spans": [
                    {"pdf_page": 1, "block_ids": [page1_block["block_id"]]},
                    {"pdf_page": 2, "block_ids": ["B-00000000000000000000"]},
                ]}, "status": "candidate", "evidence_refs": ["table:1:continued"]
            }]}
            _, stage = self.run_review(root, "review-spanning-table", manifest, candidate_manifest, candidate, expected=expected)
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))["cards"]
            card = next(card for card in cards if card["category"] == "missing_expected_item"
                        and card["expected_location"]["label"] == "Table 1 — Limits")
            self.assertEqual([entry["pdf_page"] for entry in card["source_locations"]], [1, 2])

    def test_different_parser_block_segmentation_keeps_page_alignment_unknown(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            second_manifest = self.controlled_candidate_stage(candidate_manifest, "controlled-split", [], split_first_block=True)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate)
            _, stage = self.run_review(root, "review-split", manifest, candidate_manifest, candidate,
                                       expected=expected, second=second_manifest)
            cards = json.loads((stage / "cards.json").read_text(encoding="utf-8"))["cards"]
            self.assertTrue(any(card["category"] == "candidate_alignment_unknown" and card["source_locations"][0]["pdf_page"] == 1 for card in cards))
            self.assertFalse(any(card["category"] == "candidate_block_missing" for card in cards))

    def test_same_request_is_idempotent_and_changed_inventory_conflicts_without_overwrite(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, _, candidate = self.candidate_stage(root)
            expected = self.make_inventory(candidate["source"]["sha256"], candidate)
            self.run_review(root, "review-replay", manifest, candidate_manifest, candidate, expected=expected)
            stage = manifest.parent / "source-stages" / "review-replay"
            before = {path.relative_to(stage).as_posix(): path.read_bytes() for path in stage.rglob("*") if path.is_file()}
            request_path = root / "review-replay-request.json"
            request = json.loads(request_path.read_text(encoding="utf-8"))
            request["expected_inventory_path"] = str(root / "expected.json")
            request_path.write_text(json.dumps(request), encoding="utf-8")
            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT / "scripts") + os.pathsep + env.get("PYTHONPATH", "")
            repeated = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "--request", str(request_path)], cwd=ROOT,
                                      capture_output=True, text=True, encoding="utf-8", env=env, check=False)
            self.assertEqual(repeated.returncode, 0, repeated.stdout + repeated.stderr)
            self.assertEqual(json.loads(repeated.stdout)["code"], "idempotent")
            changed = json.loads((root / "expected.json").read_text(encoding="utf-8"))
            changed["domains"]["chapters"]["status"] = "empty"
            (root / "expected.json").write_text(json.dumps(changed), encoding="utf-8")
            conflict = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "--request", str(request_path)], cwd=ROOT,
                                      capture_output=True, text=True, encoding="utf-8", env=env, check=False)
            self.assertEqual(conflict.returncode, 4, conflict.stdout + conflict.stderr)
            self.assertEqual(json.loads(conflict.stdout)["code"], "stage_conflict")
            self.assertEqual({path.relative_to(stage).as_posix(): path.read_bytes() for path in stage.rglob("*") if path.is_file()}, before)


if __name__ == "__main__":
    unittest.main()
