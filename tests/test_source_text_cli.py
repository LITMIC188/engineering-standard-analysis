"""Public CLI behavior for extracting traceable text candidates from PDFs."""

from __future__ import annotations

import hashlib
import importlib.util
import json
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


def text_pdf(path: Path) -> bytes:
    from reportlab.pdfgen import canvas

    writer = canvas.Canvas(str(path), pagesize=(300, 300))
    writer.drawString(30, 250, "1 Scope")
    writer.drawString(30, 220, "This synthetic clause is traceable.")
    writer.showPage()
    writer.drawString(30, 250, "Table 1 — Limits")
    writer.drawString(30, 220, "Maximum: 12 mm")
    writer.showPage()
    writer.showPage()
    writer.save()
    return path.read_bytes()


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
