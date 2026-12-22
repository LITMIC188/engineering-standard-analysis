"""Public CLI contract for consuming an independently frozen OCR source."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import local_parser
import verify_source


def canonical_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class VerifiedAnalysisCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "scanned.pdf"
        from pypdf import PdfWriter
        writer = PdfWriter()
        writer.add_blank_page(width=400, height=400)
        with self.source.open("wb") as stream:
            writer.write(stream)
        parser_doc = local_parser.extract_document(self.source)
        self.source_hash = parser_doc["sha256"]
        page = parser_doc["pages"][0]
        self.locator = page["locator"]
        body = "4.1 Pressure test\nThe valve shall sustain 10 kPa."
        self.extraction = {
            **parser_doc,
            "kind": "raw_ocr",
            "complete": True,
            "physical_page_count": 1,
            "pages": [{**page, "text": body}],
            "warnings": [],
        }
        self.raw_ocr = self.root / "raw-ocr.json"
        self.raw_ocr.write_text('{"controlled_test":true}\n', encoding="utf-8")
        self.extraction["raw_ocr_artifact"] = str(self.raw_ocr)
        self.extraction["raw_ocr_sha256"] = sha(self.raw_ocr)
        self.image = self.root / "page-1.png"
        self.image.write_bytes(bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
            "0000000b49444154789c636000020000050001a5f645400000000049454e44ae426082"))
        self.extraction["page_image_reviews"] = [{
            "page": 1, "image_file": str(self.image), "image_sha256": sha(self.image),
            "review_record": {"reviewer": "SYNTHETIC FIXTURE ONLY",
                              "reviewed_at": "2099-01-01",
                              "approval_evidence": "synthetic fixture; no human review"},
        }]
        self.extraction_path = self.root / "extraction.json"
        save(self.extraction_path, self.extraction)
        self.ref = {"file": str(self.source), "sha256": self.source_hash,
                    "pdf_page": 1, "page_kind": "pdf", "locator": self.locator}
        self.clauses = {
            "schema_version": "2.0", "standard_id": "SYN-OCR", "edition": "1",
            "source": {"file": str(self.source), "sha256": self.source_hash},
            "blocks": [{"block_id": "B1", "clause_id": "4.1", "kind": "clause",
                        "source_lang": "en", "original_text": body, "source": self.ref}],
        }
        self.clauses_path = self.root / "clauses.json"
        save(self.clauses_path, self.clauses)
        self.checklist = [{"inventory_kind": "pages", "inventory_id": self.locator,
                           "status": "complete", "kind": "page"}]
        self.inventory = {"pages": [self.locator], "chapters": [],
                          "normative_annexes": [], "tables": [], "figures": [], "references": [],
                          "informative_annexes": [], "normative_reference_basis": [],
                          "source_sha256": self.source_hash,
                          "annex_identity_aliases": [], "distinct_normative_annex_count": 0}
        self.review = {"reviewer": "SYNTHETIC FIXTURE ONLY", "reviewed_at": "2099-01-01",
                       "approval_evidence": "synthetic fixture; no human review"}
        self.checklist_path = self.root / "checklist.json"
        self.inventory_path = self.root / "inventory.json"
        self.review_path = self.root / "source-review.json"
        save(self.checklist_path, self.checklist)
        save(self.inventory_path, self.inventory)
        save(self.review_path, self.review)
        self.article_path = self.root / "canonical.md"
        self.article_path.write_bytes(verify_source.canonical_source_article(self.clauses))
        self.registry = {"schema_version": "1.0", "source_sha256": self.source_hash,
                         "headings": []}
        self.registry_path = self.root / "heading-registry.json"
        save(self.registry_path, self.registry)
        self.frozen_path = self.root / "verified-source.json"
        self.frozen = verify_source.verify_source(
            self.clauses, self.extraction, self.checklist, self.review,
            self.article_path, expected_inventory=self.inventory,
            heading_registry=self.registry,
        )
        self.snapshot_article = self.root / "source-verification" / "03_Original_Verified.md"
        self.snapshot_article.parent.mkdir(parents=True)
        self.snapshot_article.write_bytes(self.article_path.read_bytes())
        self.frozen["article_path"] = str(self.snapshot_article)
        self.snapshot_registry = self.root / "source-verification" / "heading-registry.json"
        save(self.snapshot_registry, self.registry)
        self.frozen["heading_registry_path"] = str(self.snapshot_registry)
        save(self.frozen_path, self.frozen)
        self.annotations = {
            "schema_version": "2.0", "standard_id": "SYN-OCR", "edition": "1",
            "source_complete": False, "coverage_review": {}, "requirements": [{
                "requirement_id": "R1", "block_id": "B1", "quote": "The valve shall sustain 10 kPa.",
                "summary": "Pressure test", "requirement_level": "mandatory",
                "applicability": "applicable", "review_status": "draft",
                "fields": {"acceptance_criteria": {"quote": "10 kPa", "value": "10 kPa"}},
                "not_required": [],
            }],
        }
        self.annotations_path = self.root / "annotations.json"
        save(self.annotations_path, self.annotations)
        self.package_path = self.root / "source-verification.json"
        refs = {
            "clauses": self.clauses_path, "extraction": self.extraction_path,
            "checklist": self.checklist_path, "source_review": self.review_path,
            "article": self.article_path, "inventory": self.inventory_path,
            "heading_registry": self.registry_path, "verified_source": self.frozen_path,
        }
        save(self.package_path, {"schema_version": "1.0", "evidence": {
            name: {"path": str(path), "sha256": sha(path)} for name, path in refs.items()
        }})

    def tearDown(self):
        self.temp.cleanup()

    def cli(self, *args):
        return subprocess.run([sys.executable, str(SCRIPTS / "esa.py"), *map(str, args)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace")

    def assert_package_rejected(self, expected_error):
        out = self.root / "rejected-analysis"
        result = self.cli("full-analysis", "--clauses", self.clauses_path,
                          "--annotations", self.annotations_path,
                          "--source-verification", self.package_path, "--out", out)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(expected_error, result.stderr)
        self.assertFalse(out.exists())

    def refresh_evidence_hash(self, name):
        package = json.loads(self.package_path.read_text(encoding="utf-8"))
        evidence_path = Path(package["evidence"][name]["path"])
        package["evidence"][name]["sha256"] = sha(evidence_path)
        save(self.package_path, package)

    def test_public_full_analysis_consumes_reverified_ocr_package(self):
        out = self.root / "analysis"
        result = self.cli("full-analysis", "--clauses", self.clauses_path,
                          "--annotations", self.annotations_path,
                          "--source-verification", self.package_path, "--out", out)
        self.assertEqual(result.returncode, 0, result.stderr)
        requirements = json.loads((out / "requirements.json").read_text(encoding="utf-8"))
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue((out / "requirements-matrix.csv").is_file())
        self.assertEqual(requirements["requirements"][0]["review_status"], "draft")
        self.assertFalse(any(r["review_status"] == "approved" for r in requirements["requirements"]))
        self.assertTrue(requirements["source_page_coverage"]["complete"])
        self.assertFalse(requirements["source_complete"])
        self.assertFalse(manifest["source_complete"])
        self.assertFalse(manifest["coverage"]["complete"])
        self.assertEqual(manifest["source_verification"]["review_status"], "source_checked")
        self.assertFalse(manifest["source_verification"]["source_review_is_professional_approval"])
        dependency_paths = [x["path"] for x in manifest["source_verification"]["dependencies"]]
        self.assertIn(str(self.image.resolve()), dependency_paths)
        self.assertIn(str(self.snapshot_article.resolve()), dependency_paths)
        self.assertIn(str(self.snapshot_registry.resolve()), dependency_paths)

    def test_public_full_analysis_without_package_keeps_local_parser_contract(self):
        out = self.root / "analysis-without-package"
        result = self.cli("full-analysis", "--clauses", self.clauses_path,
                          "--annotations", self.annotations_path, "--out", out)
        self.assertEqual(result.returncode, 2)
        self.assertIn("untraceable block quote", result.stderr)
        self.assertFalse(out.exists())

    def test_modified_ocr_extraction_is_rejected_before_analysis_output(self):
        extraction = json.loads(self.extraction_path.read_text(encoding="utf-8"))
        extraction["pages"][0]["text"] += " altered"
        save(self.extraction_path, extraction)
        out = self.root / "analysis-tampered-extraction"
        result = self.cli("full-analysis", "--clauses", self.clauses_path,
                          "--annotations", self.annotations_path,
                          "--source-verification", self.package_path, "--out", out)
        self.assertEqual(result.returncode, 2)
        self.assertIn("evidence SHA256 mismatch: extraction", result.stderr)
        self.assertFalse(out.exists())

    def test_modified_source_pdf_is_rejected(self):
        self.source.write_bytes(b"changed source bytes")
        self.assert_package_rejected("Local PDF extraction failed")

    def test_modified_raw_ocr_artifact_is_rejected(self):
        self.raw_ocr.write_text('{"controlled_test":false}\n', encoding="utf-8")
        self.assert_package_rejected("raw OCR artifact SHA256 mismatch")

    def test_ocr_artifact_and_page_image_hashes_are_checked_without_text_difference(self):
        extraction = json.loads(self.extraction_path.read_text(encoding="utf-8"))
        parser_doc = local_parser.extract_document(self.source)
        extraction["pages"][0]["text"] = parser_doc["pages"][0]["text"]
        save(self.extraction_path, extraction)
        self.refresh_evidence_hash("extraction")
        self.raw_ocr.write_text('{"controlled_test":false}\n', encoding="utf-8")
        self.assert_package_rejected("raw OCR artifact SHA256 mismatch")
        self.raw_ocr.write_text('{"controlled_test":true}\n', encoding="utf-8")
        self.image.write_bytes(self.image.read_bytes() + b"tampered")
        self.assert_package_rejected("OCR page image SHA256 mismatch")

    def test_modified_clauses_are_rejected(self):
        clauses = json.loads(self.clauses_path.read_text(encoding="utf-8"))
        clauses["blocks"][0]["original_text"] += " changed"
        save(self.clauses_path, clauses)
        self.assert_package_rejected("evidence SHA256 mismatch: clauses")

    def test_modified_frozen_snapshot_is_rejected(self):
        frozen = json.loads(self.frozen_path.read_text(encoding="utf-8"))
        frozen["review_status"] = "approved"
        save(self.frozen_path, frozen)
        self.assert_package_rejected("evidence SHA256 mismatch: verified_source")

    def test_modified_canonical_article_is_rejected(self):
        self.article_path.write_bytes(self.article_path.read_bytes() + b"\nchanged\n")
        self.assert_package_rejected("evidence SHA256 mismatch: article")

    def test_modified_heading_registry_is_rejected(self):
        registry = json.loads(self.registry_path.read_text(encoding="utf-8"))
        registry["headings"].append({"heading_id": "fake"})
        save(self.registry_path, registry)
        self.assert_package_rejected("evidence SHA256 mismatch: heading_registry")

    def test_modified_page_image_is_rejected(self):
        self.image.write_bytes(self.image.read_bytes() + b"tampered")
        self.assert_package_rejected("OCR page image SHA256 mismatch")

    def test_forged_source_checked_status_cannot_hide_missing_ocr_page(self):
        extraction = json.loads(self.extraction_path.read_text(encoding="utf-8"))
        extraction["pages"] = []
        save(self.extraction_path, extraction)
        self.refresh_evidence_hash("extraction")
        self.assert_package_rejected("extraction page inventory differs from local re-extraction")

    def test_unverified_snapshot_status_is_rejected_even_when_package_hash_matches(self):
        frozen = json.loads(self.frozen_path.read_text(encoding="utf-8"))
        frozen["source_complete"] = False
        save(self.frozen_path, frozen)
        self.refresh_evidence_hash("verified_source")
        self.assert_package_rejected("verified source snapshot is not source_checked")

    def test_snapshot_without_explicit_empty_blockers_is_rejected(self):
        frozen = json.loads(self.frozen_path.read_text(encoding="utf-8"))
        frozen.pop("blockers")
        save(self.frozen_path, frozen)
        self.refresh_evidence_hash("verified_source")
        self.assert_package_rejected("verified source snapshot blockers must be an empty list")

    def test_missing_page_image_review_is_rejected(self):
        extraction = json.loads(self.extraction_path.read_text(encoding="utf-8"))
        extraction["page_image_reviews"] = []
        save(self.extraction_path, extraction)
        self.refresh_evidence_hash("extraction")
        self.assert_package_rejected("OCR page image reviews do not match the complete PDF page inventory")

    def test_unknown_source_package_fields_are_rejected(self):
        package = json.loads(self.package_path.read_text(encoding="utf-8"))
        package["trusted"] = True
        save(self.package_path, package)
        self.assert_package_rejected("source verification package has unknown or missing fields")

    def test_duplicate_source_package_json_keys_are_rejected(self):
        self.package_path.write_text('{"schema_version":"1.0","schema_version":"1.0","evidence":{}}\n', encoding="utf-8")
        self.assert_package_rejected("duplicate JSON key: schema_version")


if __name__ == "__main__":
    unittest.main()
