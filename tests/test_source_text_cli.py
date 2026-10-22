"""Public CLI behavior for extracting traceable text candidates from PDFs."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "source_text.py"
FIXTURE_PATH = ROOT / "tests" / "test_job_preflight_cli.py"
FIXTURE_SPEC = importlib.util.spec_from_file_location("preflight_fixture", FIXTURE_PATH)
assert FIXTURE_SPEC is not None and FIXTURE_SPEC.loader is not None
fixture = importlib.util.module_from_spec(FIXTURE_SPEC)
FIXTURE_SPEC.loader.exec_module(fixture)


def text_pdf(path: Path, first_text: str = "1 Scope") -> bytes:
    from reportlab.pdfgen import canvas

    writer = canvas.Canvas(str(path), pagesize=(300, 300))
    writer.drawString(30, 250, first_text)
    writer.drawString(30, 220, "This synthetic clause is traceable.")
    writer.showPage()
    writer.drawString(30, 250, "Table 1 — Limits")
    writer.drawString(30, 220, "Maximum: 12 mm")
    writer.showPage()
    writer.showPage()
    writer.save()
    return path.read_bytes()


def mixed_image_text_pdf(path: Path) -> bytes:
    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    image_data = io.BytesIO()
    Image.new("RGB", (12, 12), color=(20, 80, 140)).save(image_data, format="PNG")
    image_data.seek(0)
    writer = canvas.Canvas(str(path), pagesize=(300, 300))
    writer.drawString(30, 250, "Visible text beside an image")
    writer.drawImage(ImageReader(image_data), 30, 80, width=60, height=60)
    writer.showPage()
    writer.save()
    return path.read_bytes()


def preface_then_chapters_pdf(path: Path) -> bytes:
    content = b"BT /F1 12 Tf 30 250 Td (Preface paragraph) Tj 0 -30 Td (1 Scope) Tj 0 -30 Td (2 Requirements) Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + content + b"endstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref_offset = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    pdf.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    pdf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(pdf)
    return bytes(pdf)


def text_pdf_with_unreadable_xobjects(path: Path) -> bytes:
    content = b"BT /F1 12 Tf 30 250 Td (Text extraction still works.) Tj ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Resources << /Font << /F1 4 0 R >> /XObject (not-a-dictionary) >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + content + b"endstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref_offset = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    pdf.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    pdf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(pdf)
    return bytes(pdf)


class SourceTextCliTests(unittest.TestCase):
    def prepare_stage(self, root: Path, source_lang: str = "en", stage_id: str = "text-001") -> tuple[Path, Path, Path, Path, bytes]:
        source, jobs, preflight_request, _ = fixture.JobPreflightCliTests().prepare(root)
        pdf_bytes = text_pdf(source)
        register = subprocess.run(
            [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"), "register", "--request", str(preflight_request)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(register.returncode, 0, register.stdout + register.stderr)
        request_path = root / "source-request.json"
        request_path.write_text(json.dumps({
            "schema_version": "1.0",
            "manifest_path": str(jobs / "JOB-001" / "manifest.json"),
            "stage_id": stage_id,
            "source_lang": source_lang,
            "input_kind": "synthetic",
        }), encoding="utf-8")
        return source, jobs, request_path, jobs / "JOB-001" / "source-stages" / stage_id, pdf_bytes

    def invoke(self, request: Path, expected: int = 0) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(CLI), "--request", str(request)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_mult_page_text_pdf_commits_raw_candidates_inventory_preview_and_stage_manifest(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, jobs, request_path, stage, pdf_bytes = self.prepare_stage(root)
            result = self.invoke(request_path)
            response = json.loads(result.stdout)
            self.assertEqual(response["status"], "complete")
            self.assertEqual(set(response["output_files"]), {
                "raw/extraction.json", "candidates.json", "inventory.json", "preview.md", "stage-manifest.json",
            })
            raw = json.loads((stage / "raw" / "extraction.json").read_text(encoding="utf-8"))
            candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            inventory = json.loads((stage / "inventory.json").read_text(encoding="utf-8"))
            stage_manifest = json.loads((stage / "stage-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual([page["pdf_page"] for page in raw["pages"]], [1, 2, 3])
            self.assertEqual(raw["pages"][2]["text"], "")
            self.assertEqual(candidates["source"]["sha256"], hashlib.sha256(pdf_bytes).hexdigest())
            self.assertEqual(candidates["source"]["physical_pages"], 3)
            self.assertEqual(candidates["input_kind"], "synthetic")
            self.assertEqual(candidates["producer"]["execution_kind"], "actual_local")
            self.assertTrue(candidates["blocks"])
            self.assertTrue(all(block["block_id"].startswith("B-") for block in candidates["blocks"]))
            self.assertEqual(set(inventory["domains"]), {
                "pages", "chapters", "normative_annexes", "tables", "figures", "references",
            })
            self.assertEqual(stage_manifest["status"], "complete")
            self.assertEqual(stage_manifest["source_sha256"], hashlib.sha256(pdf_bytes).hexdigest())
            self.assertNotIn("source_checked", candidates)
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), hashlib.sha256(pdf_bytes).hexdigest())
            try:
                import jsonschema
            except ImportError:
                self.skipTest("jsonschema is not installed; schema validation is an optional local check")
            schema_paths = {
                "source_text_request": request_path,
                "source_extraction": stage / "raw" / "extraction.json",
                "source_candidates": stage / "candidates.json",
                "source_inventory": stage / "inventory.json",
                "source_stage_manifest": stage / "stage-manifest.json",
            }
            for schema_name, data_path in schema_paths.items():
                with self.subTest(schema=schema_name):
                    schema = json.loads((ROOT / "schemas" / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
                    jsonschema.validate(json.loads(data_path.read_text(encoding="utf-8")), schema)

    def test_xobject_detection_failure_is_visible_as_unknown_in_public_outputs(self) -> None:
        phase = os.environ.get("ESA_REVIEW_IMAGE_PHASE")
        evidence_root = ROOT.parent / "development-evidence" / "review-image"
        if phase:
            evidence_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, jobs, preflight_request, _ = fixture.JobPreflightCliTests().prepare(root)
            pdf_bytes = text_pdf_with_unreadable_xobjects(source)
            register = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"), "register", "--request", str(preflight_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(register.returncode, 0, register.stdout + register.stderr)
            request = root / "source-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(jobs / "JOB-001" / "manifest.json"),
                "stage_id": "text-image-unknown", "source_lang": "en", "input_kind": "synthetic",
            }), encoding="utf-8")
            stage = jobs / "JOB-001" / "source-stages" / "text-image-unknown"
            result = self.invoke(request)
            raw = json.loads((stage / "raw" / "extraction.json").read_text(encoding="utf-8"))
            candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            preview = (stage / "preview.md").read_text(encoding="utf-8")
            if phase:
                (evidence_root / f"review-image-source-{phase}.pdf").write_bytes(source.read_bytes())
                (evidence_root / f"review-image-request-{phase}.json").write_bytes(request.read_bytes())
                for name, contents in {
                    "raw/extraction.json": (stage / "raw" / "extraction.json").read_bytes(),
                    "candidates.json": (stage / "candidates.json").read_bytes(),
                    "preview.md": (stage / "preview.md").read_bytes(),
                }.items():
                    evidence_path = evidence_root / f"{phase}-{Path(name).name}"
                    evidence_path.write_bytes(contents)
                evidence = {
                    "argv": [sys.executable, "-X", "utf8", str(CLI), "--request", str(request)],
                    "exit_code": result.returncode,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "text_extraction_succeeded": "Text extraction still works." in raw["pages"][0]["text"],
                    "raw_warnings": raw["pages"][0]["warnings"],
                }
                (evidence_root / f"review-image-cli-evidence-{phase}.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
            self.assertIn("Text extraction still works.", raw["pages"][0]["text"])
            self.assertIn("image_region_detection_unknown", raw["pages"][0]["warnings"])
            self.assertIn("image_region_detection_unknown", candidates["pages"][0]["warnings"])
            self.assertIn("image_region_detection_unknown", preview)
            self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), hashlib.sha256(pdf_bytes).digest())

    def test_same_request_is_idempotent_and_changed_request_conflicts_without_overwrite(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request, stage, _ = self.prepare_stage(root)
            first = json.loads(self.invoke(request).stdout)
            before = {path.relative_to(stage).as_posix(): path.read_bytes() for path in stage.rglob("*") if path.is_file()}

            repeated = json.loads(self.invoke(request).stdout)

            self.assertEqual(repeated["code"], "idempotent")
            self.assertEqual({path.relative_to(stage).as_posix(): path.read_bytes() for path in stage.rglob("*") if path.is_file()}, before)
            data = json.loads(request.read_text(encoding="utf-8"))
            data["source_lang"] = "fr"
            request.write_text(json.dumps(data), encoding="utf-8")
            conflict = json.loads(self.invoke(request, expected=4).stdout)
            self.assertEqual(conflict["status"], "conflict")
            self.assertEqual(conflict["code"], "stage_conflict")
            self.assertEqual({path.relative_to(stage).as_posix(): path.read_bytes() for path in stage.rglob("*") if path.is_file()}, before)
            self.assertEqual(first["status"], "complete")

    def test_block_ids_do_not_depend_on_stage_id(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, stage, _ = self.prepare_stage(root)
            self.invoke(request)
            first = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            second_request = root / "second-request.json"
            data = json.loads(request.read_text(encoding="utf-8"))
            data["stage_id"] = "text-002"
            second_request.write_text(json.dumps(data), encoding="utf-8")
            self.invoke(second_request)
            second = json.loads((jobs / "JOB-001" / "source-stages" / "text-002" / "candidates.json").read_text(encoding="utf-8"))
            self.assertEqual([item["block_id"] for item in first["blocks"]], [item["block_id"] for item in second["blocks"]])

    def test_mixed_text_and_image_page_keeps_text_and_marks_unread_image_and_attachments(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, jobs, preflight_request, _ = fixture.JobPreflightCliTests().prepare(root)
            mixed_pdf = mixed_image_text_pdf(source)
            register = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"), "register", "--request", str(preflight_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(register.returncode, 0, register.stdout + register.stderr)
            request = root / "source-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(jobs / "JOB-001" / "manifest.json"),
                "stage_id": "mixed-001", "source_lang": "en", "input_kind": "synthetic",
            }), encoding="utf-8")
            stage = jobs / "JOB-001" / "source-stages" / "mixed-001"

            self.invoke(request)

            raw = json.loads((stage / "raw" / "extraction.json").read_text(encoding="utf-8"))
            candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(raw["pages"][0]["text"], "Visible text beside an image\n")
            self.assertIn("image_region_present_unread", raw["pages"][0]["warnings"])
            self.assertEqual(candidates["blocks"][0]["original_text"], raw["pages"][0]["text"])
            self.assertIn("embedded_attachments_not_extracted_or_verified", candidates["limitations"])
            self.assertEqual(raw["attachment_handling"], "not_extracted_or_verified")
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), hashlib.sha256(mixed_pdf).hexdigest())

    def test_missing_pypdf_blocks_without_creating_a_stage(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, stage, _ = self.prepare_stage(root)
            environment = dict(os.environ)
            environment["PYTHONPATH"] = ""
            environment["PATH"] = ""

            result = subprocess.run(
                [sys.executable, "-S", "-X", "utf8", str(CLI), "--request", str(request)],
                cwd=ROOT, env=environment, capture_output=True, text=True, encoding="utf-8", check=False,
            )

            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            response = json.loads(result.stdout)
            self.assertEqual(response["status"], "blocked")
            self.assertEqual(response["code"], "pdf_text_reader_missing")
            self.assertFalse(stage.exists())
            self.assertFalse((jobs / "JOB-001" / "source-stages").exists())

    def test_unsafe_stage_id_is_rejected_without_writing_outside_job(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _, _ = self.prepare_stage(root)
            data = json.loads(request.read_text(encoding="utf-8"))
            data["stage_id"] = "../escape"
            request.write_text(json.dumps(data), encoding="utf-8")

            result = self.invoke(request, expected=3)

            self.assertEqual(json.loads(result.stdout)["code"], "invalid_stage_id")
            self.assertFalse((jobs / "escape").exists())
            self.assertFalse((jobs / "JOB-001" / "source-stages").exists())

    def test_annex_title_is_an_unverified_inventory_candidate(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, jobs, preflight_request, _ = fixture.JobPreflightCliTests().prepare(root)
            pdf_bytes = text_pdf(source, first_text="Annex A (normative)")
            register = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"), "register", "--request", str(preflight_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(register.returncode, 0, register.stdout + register.stderr)
            request = root / "annex-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(jobs / "JOB-001" / "manifest.json"),
                "stage_id": "annex-001", "source_lang": "en", "input_kind": "synthetic",
            }), encoding="utf-8")

            self.invoke(request)

            inventory = json.loads((jobs / "JOB-001" / "source-stages" / "annex-001" / "inventory.json").read_text(encoding="utf-8"))
            candidate = inventory["domains"]["normative_annexes"]["items"][0]
            self.assertEqual(candidate["status"], "candidate")
            self.assertIn("Annex A", candidate["label"])
            self.assertEqual(candidate["source"]["pdf_page"], 1)
            self.assertEqual(inventory["domains"]["normative_annexes"]["status"], "candidate_scan_only")

    def test_chapter_titles_after_preface_are_inventory_candidates_with_page_and_block_location(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, jobs, preflight_request, _ = fixture.JobPreflightCliTests().prepare(root)
            pdf_bytes = preface_then_chapters_pdf(source)
            register = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"), "register", "--request", str(preflight_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(register.returncode, 0, register.stdout + register.stderr)
            request = root / "chapters-request.json"
            request.write_text(json.dumps({
                "schema_version": "1.0", "manifest_path": str(jobs / "JOB-001" / "manifest.json"),
                "stage_id": "chapters-001", "source_lang": "en", "input_kind": "synthetic",
            }), encoding="utf-8")

            self.invoke(request)

            stage = jobs / "JOB-001" / "source-stages" / "chapters-001"
            candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            inventory = json.loads((stage / "inventory.json").read_text(encoding="utf-8"))
            self.assertEqual(candidates["blocks"][0]["original_text"], "Preface paragraph\n1 Scope\n2 Requirements")
            chapter_items = inventory["domains"]["chapters"]["items"]
            self.assertEqual([item["label"] for item in chapter_items], ["1 Scope", "2 Requirements"])
            self.assertTrue(all(item["source"]["pdf_page"] == 1 for item in chapter_items))
            self.assertTrue(all(item["source"]["block_ids"] == [candidates["blocks"][0]["block_id"]] for item in chapter_items))
            self.assertEqual(inventory["domains"]["chapters"]["status"], "candidate_scan_only")
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), hashlib.sha256(pdf_bytes).hexdigest())

    def test_registered_source_drift_blocks_replay_without_replacing_stage(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, _, request, stage, _ = self.prepare_stage(root)
            self.invoke(request)
            before = {path.relative_to(stage).as_posix(): path.read_bytes() for path in stage.rglob("*") if path.is_file()}
            source.write_bytes(source.read_bytes() + b"\n")

            result = self.invoke(request, expected=4)

            response = json.loads(result.stdout)
            self.assertEqual(response["status"], "conflict")
            self.assertEqual(response["code"], "source_hash_mismatch")
            self.assertEqual({path.relative_to(stage).as_posix(): path.read_bytes() for path in stage.rglob("*") if path.is_file()}, before)

    def test_modified_candidate_output_is_a_non_overwriting_conflict(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request, stage, _ = self.prepare_stage(root)
            self.invoke(request)
            candidate = stage / "candidates.json"
            original = candidate.read_bytes()
            candidate.write_bytes(original + b" ")

            response = json.loads(self.invoke(request, expected=4).stdout)

            self.assertEqual(response["status"], "conflict")
            self.assertEqual(response["code"], "stage_conflict")
            self.assertEqual(candidate.read_bytes(), original + b" ")


if __name__ == "__main__":
    unittest.main()
