"""Public CLI behavior for OCR candidates and page image evidence."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "source_ocr.py"
FIXTURE_PATH = ROOT / "tests" / "test_job_preflight_cli.py"
FIXTURE_SPEC = importlib.util.spec_from_file_location("preflight_fixture", FIXTURE_PATH)
assert FIXTURE_SPEC is not None and FIXTURE_SPEC.loader is not None
fixture = importlib.util.module_from_spec(FIXTURE_SPEC)
FIXTURE_SPEC.loader.exec_module(fixture)


def scanned_pdf(path: Path, page_count: int = 2) -> bytes:
    from io import BytesIO

    from PIL import Image, ImageDraw
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader

    writer = canvas.Canvas(str(path), pagesize=(300, 300))
    scan = Image.new("RGB", (600, 600), "white")
    ImageDraw.Draw(scan).text((30, 40), "1 Scope\nSynthetic scanned source", fill="black")
    raster = BytesIO()
    scan.save(raster, format="PNG")
    for page in range(page_count):
        if page == 0:
            writer.drawImage(ImageReader(BytesIO(raster.getvalue())), 0, 0, width=300, height=300)
        writer.showPage()
    writer.save()
    return path.read_bytes()


PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDAT\x08\xd7c\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)


class SourceOcrCliTests(unittest.TestCase):
    def prepare_stage(self, root: Path, *, input_kind: str = "synthetic", stage_id: str = "ocr-001", page_count: int = 2) -> tuple[Path, Path, Path, Path, bytes]:
        source, jobs, preflight_request, _ = fixture.JobPreflightCliTests().prepare(root)
        pdf_bytes = scanned_pdf(source, page_count)
        register = subprocess.run(
            [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"), "register", "--request", str(preflight_request)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
        )
        self.assertEqual(register.returncode, 0, register.stdout + register.stderr)
        request_path = root / "ocr-request.json"
        request_path.write_text(json.dumps({
            "schema_version": "1.0",
            "manifest_path": str(jobs / "JOB-001" / "manifest.json"),
            "stage_id": stage_id,
            "backend_config_path": str(root / "backend-config.json"),
            "input_kind": input_kind,
        }), encoding="utf-8")
        return source, jobs, request_path, jobs / "JOB-001" / "source-stages" / stage_id, pdf_bytes

    def controlled_backend(self, root: Path) -> Path:
        renderer = root / "fake_renderer.py"
        renderer.write_text(
            "import argparse, pathlib\n"
            "p=argparse.ArgumentParser(); p.add_argument('--pdf', required=True); p.add_argument('--output-dir', required=True); p.add_argument('--dpi', type=int, required=True); p.add_argument('--expected-pages', type=int, required=True); a=p.parse_args()\n"
            "out=pathlib.Path(a.output_dir); out.mkdir(parents=True, exist_ok=True)\n"
            "png=" + repr(PNG_1X1) + "\n"
            "[(out/f'page-{page:02d}.png').write_bytes(png) for page in range(1, a.expected_pages + 1)]\n",
            encoding="utf-8",
        )
        worker = root / "fake_worker.py"
        worker.write_text(
            "import json, sys\n"
            "request=json.load(sys.stdin)\n"
            "print(json.dumps({'schema_version':'1.0','component':'controlled-test-worker','component_version':'1','page':request['page'],'status':'ok','result':[{'text':'范围 Scope','confidence':0.97,'bbox':None}] if request['page']==1 else []}, ensure_ascii=False))\n",
            encoding="utf-8",
        )
        config_path = root / "backend-config.json"
        config_path.write_text(json.dumps({
            "schema_version": "1.0",
            "backend_kind": "controlled_test",
            "python_executable": sys.executable,
            "renderer_executable": sys.executable,
            "renderer_arguments": [str(renderer)],
            "worker_command": [sys.executable, str(worker)],
            "models": {},
        }), encoding="utf-8")
        return config_path

    def replace_worker(self, root: Path, source: str) -> None:
        (root / "fake_worker.py").write_text(source, encoding="utf-8")

    def invoke(self, request: Path, expected: int = 0) -> subprocess.CompletedProcess[str]:
        child_env = os.environ.copy()
        child_env["PYTHONIOENCODING"] = "cp1252"
        result = subprocess.run(
            [sys.executable, str(CLI), "--request", str(request)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", env=child_env, check=False,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def test_controlled_scan_pdf_commits_traceable_candidates_and_page_images(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, pdf_bytes = self.prepare_stage(root)
            self.controlled_backend(root)

            response = json.loads(self.invoke(request_path).stdout)

            self.assertEqual(response["status"], "complete")
            self.assertEqual(set(response["output_files"]), {
                "backend-run.json", "candidates.json", "inventory.json", "preview.md",
                "raw/ocr.json", "pages/page-0001.png", "pages/page-0002.png", "stage-manifest.json",
            })
            self.assertEqual((stage / "pages" / "page-0001.png").read_bytes(), PNG_1X1)
            candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(candidates["source"]["sha256"], hashlib.sha256(pdf_bytes).hexdigest())
            self.assertEqual(candidates["producer"]["execution_kind"], "controlled_test")
            self.assertEqual(candidates["producer"]["kind"], "ocr")
            self.assertEqual([page["pdf_page"] for page in candidates["pages"]], [1, 2])
            self.assertEqual(candidates["pages"][1]["text_status"], "empty")
            self.assertTrue(candidates["pages"][1]["image_sha256"])
            self.assertEqual(len(candidates["blocks"]), 1)
            self.assertEqual(candidates["blocks"][0]["original_text"], "范围 Scope")
            backend_run = json.loads((stage / "backend-run.json").read_text(encoding="utf-8"))
            self.assertEqual(backend_run["execution_kind"], "controlled_test")
            self.assertEqual(backend_run["pages"][1]["status"], "empty")
            self.assertEqual(hashlib.sha256((stage / "pages" / "page-0001.png").read_bytes()).hexdigest(), candidates["pages"][0]["image_sha256"])
            try:
                import jsonschema
            except ImportError:
                self.skipTest("jsonschema is not installed; schema validation is an optional local check")
            schema_paths = {
                "source_ocr_request": request_path,
                "source_ocr_backend_config": root / "backend-config.json",
                "source_candidates": stage / "candidates.json",
                "source_inventory": stage / "inventory.json",
                "source_ocr_raw": stage / "raw" / "ocr.json",
                "source_ocr_backend_run": stage / "backend-run.json",
                "source_stage_manifest": stage / "stage-manifest.json",
            }
            for schema_name, data_path in schema_paths.items():
                with self.subTest(schema=schema_name):
                    schema = json.loads((ROOT / "schemas" / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
                    jsonschema.validate(json.loads(data_path.read_text(encoding="utf-8")), schema)

    def test_ten_page_controlled_renderer_keeps_numeric_physical_page_order(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, _ = self.prepare_stage(root, stage_id="ocr-ten", page_count=10)
            self.controlled_backend(root)

            self.invoke(request_path)

            candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            self.assertEqual([page["pdf_page"] for page in candidates["pages"]], list(range(1, 11)))
            self.assertEqual([page["image_path"] for page in candidates["pages"]], [f"pages/page-{page:04d}.png" for page in range(1, 11)])

    def test_controlled_worker_cannot_be_used_for_user_provided_pdf(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, _ = self.prepare_stage(root, input_kind="user_provided")
            self.controlled_backend(root)

            response = json.loads(self.invoke(request_path, expected=2).stdout)

            self.assertEqual(response["status"], "blocked")
            self.assertEqual(response["code"], "controlled_test_forbidden")
            self.assertFalse(stage.exists())

    def test_worker_nonzero_exit_is_kept_as_a_located_page_failure(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, _ = self.prepare_stage(root)
            self.controlled_backend(root)
            self.replace_worker(root,
                "import json,sys\nrequest=json.load(sys.stdin)\n"
                "if request['page']==2: sys.stderr.write('private worker detail'); raise SystemExit(17)\n"
                "print(json.dumps({'schema_version':'1.0','component':'controlled-test-worker','component_version':'1','page':request['page'],'result':[{'text':'1 Scope','confidence':0.97,'bbox':None}]}))\n")

            self.invoke(request_path)

            backend_run = json.loads((stage / "backend-run.json").read_text(encoding="utf-8"))
            raw = json.loads((stage / "raw" / "ocr.json").read_text(encoding="utf-8"))
            self.assertEqual(backend_run["pages"][1]["error"], "worker_nonzero_exit")
            self.assertEqual(backend_run["pages"][1]["exit_code"], 17)
            self.assertNotIn("private worker detail", json.dumps(backend_run))
            self.assertEqual(raw["pages"][1]["status"], "failed")
            candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(candidates["pages"][1]["text_status"], "failed")
            self.assertEqual(candidates["pages"][1]["warnings"], ["worker_nonzero_exit"])

    def test_worker_timeout_is_kept_as_a_located_page_failure(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, _ = self.prepare_stage(root)
            self.controlled_backend(root)
            self.replace_worker(root,
                "import json,sys,time\nrequest=json.load(sys.stdin)\n"
                "if request['page']==2: time.sleep(3)\n"
                "print(json.dumps({'schema_version':'1.0','component':'controlled-test-worker','component_version':'1','page':request['page'],'result':[{'text':'1 Scope','confidence':0.97,'bbox':None}]}))\n")
            data = json.loads(request_path.read_text(encoding="utf-8"))
            data["timeout_seconds"] = 1
            request_path.write_text(json.dumps(data), encoding="utf-8")

            self.invoke(request_path)

            backend_run = json.loads((stage / "backend-run.json").read_text(encoding="utf-8"))
            self.assertEqual(backend_run["pages"][1]["error"], "worker_timeout")
            self.assertIsNone(backend_run["pages"][1]["exit_code"])

    def test_worker_duplicate_json_keys_are_rejected_as_a_page_result(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, _ = self.prepare_stage(root)
            self.controlled_backend(root)
            self.replace_worker(root,
                "import json,sys\nrequest=json.load(sys.stdin)\n"
                "sys.stdout.write('{\\\"schema_version\\\":\\\"1.0\\\",\\\"schema_version\\\":\\\"1.0\\\",\\\"component\\\":\\\"controlled-test-worker\\\",\\\"component_version\\\":\\\"1\\\",\\\"page\\\":'+str(request['page'])+',\\\"result\\\":[]}')\n")

            self.invoke(request_path)

            backend_run = json.loads((stage / "backend-run.json").read_text(encoding="utf-8"))
            self.assertEqual(backend_run["pages"][0]["error"], "worker_invalid_json")

    def test_low_confidence_ocr_remains_a_located_unreviewed_candidate(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, _ = self.prepare_stage(root)
            self.controlled_backend(root)
            self.replace_worker(root,
                "import json,sys\nrequest=json.load(sys.stdin)\n"
                "print(json.dumps({'schema_version':'1.0','component':'controlled-test-worker','component_version':'1','page':request['page'],'result':[{'text':'1 Scope','confidence':0.2,'bbox':None}]}))\n")

            self.invoke(request_path)

            candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            self.assertEqual(candidates["pages"][0]["text_status"], "low_confidence")
            self.assertEqual(candidates["blocks"][0]["quality_status"], "low_confidence_candidate_unreviewed")

    def test_missing_backend_configuration_is_an_explicit_block(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, _ = self.prepare_stage(root)

            response = json.loads(self.invoke(request_path, expected=2).stdout)

            self.assertEqual(response["status"], "blocked")
            self.assertEqual(response["code"], "backend_config_missing")
            self.assertFalse(stage.exists())

    def test_model_hash_mismatch_blocks_before_renderer_or_worker_execution(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, _ = self.prepare_stage(root)
            model_path = root / "model.onnx"
            model_path.write_bytes(b"not a model")
            config = {
                "schema_version": "1.0", "backend_kind": "rapidocr_onnxruntime",
                "python_executable": sys.executable,
                "renderer_executable": sys.executable,
                "models": {role: {"path": str(model_path), "sha256": "0" * 64} for role in ("det", "cls", "rec")},
            }
            (root / "backend-config.json").write_text(json.dumps(config), encoding="utf-8")

            response = json.loads(self.invoke(request_path, expected=2).stdout)

            self.assertEqual(response["status"], "blocked")
            self.assertEqual(response["code"], "model_hash_mismatch")
            self.assertFalse(stage.exists())

    def test_renderer_duplicate_numeric_page_numbers_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, _, request_path, stage, _ = self.prepare_stage(root)
            self.controlled_backend(root)
            renderer = root / "fake_renderer.py"
            renderer.write_text(
                "import argparse,pathlib\n"
                "p=argparse.ArgumentParser(); p.add_argument('--pdf',required=True); p.add_argument('--output-dir',required=True); p.add_argument('--dpi',type=int,required=True); p.add_argument('--expected-pages',type=int,required=True); a=p.parse_args()\n"
                "out=pathlib.Path(a.output_dir); out.mkdir(parents=True,exist_ok=True); png=" + repr(PNG_1X1) + "\n"
                "(out/'page-1.png').write_bytes(png); (out/'page-01.png').write_bytes(png); (out/'page-2.png').write_bytes(png)\n",
                encoding="utf-8",
            )

            response = json.loads(self.invoke(request_path, expected=2).stdout)

            self.assertEqual(response["code"], "renderer_page_set_invalid")
            self.assertFalse(stage.exists())


if __name__ == "__main__":
    unittest.main()
