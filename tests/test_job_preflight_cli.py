"""Public CLI contract tests for isolated source registration."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "job_preflight.py"


def one_page_pdf(page_count: int = 1) -> bytes:
    """Build a tiny valid PDF without depending on an installed PDF writer."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(f'{index} 0 R' for index in range(3, page_count + 3))}] /Count {page_count} >>".encode("ascii"),
    ]
    objects.extend(
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 72 72] >>" for _ in range(page_count)
    )
    body = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, value in enumerate(objects, 1):
        offsets.append(len(body))
        body.extend(f"{index} 0 obj\n".encode("ascii"))
        body.extend(value + b"\nendobj\n")
    xref_offset = len(body)
    body.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    body.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        body.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    body.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return bytes(body)


class JobPreflightCliTests(unittest.TestCase):
    def invoke(
        self, *arguments: str, expected: int = 0, env: dict[str, str] | None = None, no_site: bool = False
    ) -> subprocess.CompletedProcess[str]:
        command = [sys.executable]
        if no_site:
            command.append("-S")
        command.extend(["-X", "utf8", str(CLI), *arguments])
        result = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            env=env,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def prepare(self, root: Path, job_id: str = "JOB-001") -> tuple[Path, Path, Path, bytes]:
        inputs = root / "inputs"
        inputs.mkdir()
        source = inputs / "source.pdf"
        pdf = one_page_pdf()
        source.write_bytes(pdf)
        jobs = root / "jobs"
        jobs.mkdir()
        policy = root / "policy.json"
        policy.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "job_roots": [str(jobs)],
                    "review_vault_roots": [],
                    "production_roots": [str(root / "production")],
                }
            ),
            encoding="utf-8",
        )
        request = root / "request.json"
        request.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "job_id": job_id,
                    "standard_id": "SYNTHETIC-STD",
                    "edition": "2026-test",
                    "source_pdf": str(source),
                    "job_root": str(jobs),
                    "policy_path": str(policy),
                }
            ),
            encoding="utf-8",
        )
        return source, jobs, request, pdf

    def test_register_writes_traceable_manifest_and_leaves_source_unchanged(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, jobs, request, pdf = self.prepare(root)
            before = hashlib.sha256(source.read_bytes()).hexdigest()

            result = self.invoke("register", "--request", str(request))

            response = json.loads(result.stdout)
            job_dir = jobs / "JOB-001"
            manifest = json.loads((job_dir / "manifest.json").read_text(encoding="utf-8"))
            capabilities = json.loads((job_dir / "capabilities.json").read_text(encoding="utf-8"))
            report = json.loads((job_dir / "preflight-report.json").read_text(encoding="utf-8"))
            self.assertEqual(response["status"], "ready")
            self.assertEqual(response["code"], "ready")
            self.assertEqual(manifest["status"], "ready")
            self.assertEqual(manifest["standard_id"], "SYNTHETIC-STD")
            self.assertEqual(manifest["edition"], "2026-test")
            self.assertEqual(manifest["source_sha256"], before)
            self.assertEqual(manifest["physical_pages"], 1)
            self.assertEqual(manifest["source_pdf"], str(source.resolve()))
            self.assertEqual(manifest["policy_sha256"], hashlib.sha256((root / "policy.json").read_bytes()).hexdigest())
            self.assertEqual(capabilities["ocr_executed"], False)
            self.assertEqual(capabilities["network_performed"], False)
            self.assertEqual(capabilities["page_count_method"], "pypdf")
            self.assertEqual(report["status"], "ready")
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)
            self.assertEqual(set(response["output_files"]), {"manifest.json", "capabilities.json", "preflight-report.json"})

    def test_repeating_the_same_request_returns_the_original_registration(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root)
            first = json.loads(self.invoke("register", "--request", str(request)).stdout)
            artifact_bytes = {
                name: (jobs / "JOB-001" / name).read_bytes()
                for name in ("manifest.json", "capabilities.json", "preflight-report.json")
            }

            repeated = json.loads(self.invoke("register", "--request", str(request)).stdout)

            self.assertEqual(repeated["status"], "ready")
            self.assertEqual(repeated["artifact_sha256"], first["artifact_sha256"])
            for name, contents in artifact_bytes.items():
                self.assertEqual((jobs / "JOB-001" / name).read_bytes(), contents)

    def test_missing_local_pdf_readers_persist_a_blocked_report(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root)
            restricted_env = dict(os.environ)
            restricted_env["PATH"] = ""
            restricted_env["PYTHONPATH"] = ""

            result = self.invoke("register", "--request", str(request), expected=2, env=restricted_env, no_site=True)

            response = json.loads(result.stdout)
            manifest = json.loads((jobs / "JOB-001" / "manifest.json").read_text(encoding="utf-8"))
            report = json.loads((jobs / "JOB-001" / "preflight-report.json").read_text(encoding="utf-8"))
            self.assertEqual(response["status"], "blocked")
            self.assertEqual(response["code"], "pdf_reader_missing")
            self.assertIsNone(manifest["physical_pages"])
            self.assertEqual(report["status"], "blocked")
            self.assertTrue(report["next_steps"])

    def test_pdfinfo_is_used_when_pypdf_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root)
            fallback_env = dict(os.environ)
            pdfinfo = shutil.which("pdfinfo")
            if pdfinfo is None:
                self.skipTest("pdfinfo is not installed; pypdf is tested by the ready-registration path")
            fallback_env["PYTHONPATH"] = ""
            fallback_env["PATH"] = str(Path(pdfinfo).parent)

            self.invoke("register", "--request", str(request), env=fallback_env, no_site=True)

            manifest = json.loads((jobs / "JOB-001" / "manifest.json").read_text(encoding="utf-8"))
            capabilities = json.loads((jobs / "JOB-001" / "capabilities.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["physical_pages"], 1)
            self.assertEqual(capabilities["page_count_method"], "pdfinfo")

    def test_unreadable_pdf_blocks_without_leaking_backend_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, _, request, _ = self.prepare(root)
            source.write_bytes(b"this synthetic input is not a PDF")

            result = self.invoke("register", "--request", str(request), expected=2)

            response = json.loads(result.stdout)
            self.assertEqual(response["status"], "blocked")
            self.assertEqual(response["code"], "pdf_unreadable")
            self.assertNotIn(str(source), result.stdout + result.stderr)
            self.assertNotIn("xref", result.stdout.lower() + result.stderr.lower())

    def test_modified_edition_with_existing_job_id_is_a_non_overwriting_conflict(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root)
            self.invoke("register", "--request", str(request))
            job_dir = jobs / "JOB-001"
            before = {path.name: path.read_bytes() for path in job_dir.iterdir()}
            request_data = json.loads(request.read_text(encoding="utf-8"))
            request_data["edition"] = "2027-test"
            request.write_text(json.dumps(request_data), encoding="utf-8")

            result = self.invoke("register", "--request", str(request), expected=4)

            response = json.loads(result.stdout)
            self.assertEqual(response["status"], "conflict")
            self.assertEqual(response["code"], "job_id_conflict")
            self.assertEqual({path.name: path.read_bytes() for path in job_dir.iterdir()}, before)

    def test_path_traversal_job_id_is_rejected_before_any_output(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root, job_id="../escape")

            result = self.invoke("register", "--request", str(request), expected=3)

            self.assertEqual(json.loads(result.stdout)["status"], "rejected")
            self.assertEqual(list(jobs.iterdir()), [])

    def test_policy_cannot_select_a_production_root_for_job_output(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root)
            production = root / "production"
            production.mkdir()
            request_data = json.loads(request.read_text(encoding="utf-8"))
            request_data["job_root"] = str(production)
            request.write_text(json.dumps(request_data), encoding="utf-8")

            result = self.invoke("register", "--request", str(request), expected=3)

            self.assertEqual(json.loads(result.stdout)["status"], "rejected")
            self.assertEqual(list(jobs.iterdir()), [])
            self.assertEqual(list(production.iterdir()), [])

    def test_job_root_inside_source_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, jobs, request, _ = self.prepare(root)
            source_in_root = root / "source.pdf"
            source_in_root.write_bytes(source.read_bytes())
            request_data = json.loads(request.read_text(encoding="utf-8"))
            request_data["source_pdf"] = str(source_in_root)
            policy_path = Path(request_data["policy_path"])
            policy_data = json.loads(policy_path.read_text(encoding="utf-8"))
            policy_data["production_roots"] = [str(root.parent / f"{root.name}-production")]
            policy_path.write_text(json.dumps(policy_data), encoding="utf-8")
            request.write_text(json.dumps(request_data), encoding="utf-8")

            result = self.invoke("register", "--request", str(request), expected=3)

            self.assertEqual(json.loads(result.stdout)["code"], "source_job_scope_overlap")
            self.assertEqual(list(jobs.iterdir()), [])

    def test_modified_registered_artifact_is_reported_as_conflict(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root)
            self.invoke("register", "--request", str(request))
            manifest_path = jobs / "JOB-001" / "manifest.json"
            manifest_path.write_text(manifest_path.read_text(encoding="utf-8") + " ", encoding="utf-8")

            result = self.invoke("register", "--request", str(request), expected=4)

            self.assertEqual(json.loads(result.stdout)["code"], "corrupt_existing_job")

    def test_missing_edition_is_rejected_without_creating_a_job(self) -> None:
        for edition in (None, ""):
            with self.subTest(edition=edition), tempfile.TemporaryDirectory(dir=ROOT) as temporary:
                root = Path(temporary)
                _, jobs, request, _ = self.prepare(root)
                request_data = json.loads(request.read_text(encoding="utf-8"))
                if edition is None:
                    del request_data["edition"]
                else:
                    request_data["edition"] = edition
                request.write_text(json.dumps(request_data), encoding="utf-8")

                result = self.invoke("register", "--request", str(request), expected=3)

                self.assertEqual(json.loads(result.stdout)["status"], "rejected")
                self.assertEqual(list(jobs.iterdir()), [])

    def test_physical_page_count_uses_the_actual_multipage_pdf(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, jobs, request, _ = self.prepare(root)
            pdf = one_page_pdf(page_count=3)
            source.write_bytes(pdf)

            self.invoke("register", "--request", str(request))

            manifest = json.loads((jobs / "JOB-001" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["physical_pages"], 3)
            self.assertEqual(manifest["source_sha256"], hashlib.sha256(pdf).hexdigest())

    def test_same_standard_edition_and_bytes_at_another_path_are_identified(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            source, jobs, request, pdf = self.prepare(root)
            self.invoke("register", "--request", str(request))
            second_source = root / "inputs-copy" / "source-copy.pdf"
            second_source.parent.mkdir()
            second_source.write_bytes(pdf)
            request_data = json.loads(request.read_text(encoding="utf-8"))
            request_data["job_id"] = "JOB-002"
            request_data["source_pdf"] = str(second_source)
            request.write_text(json.dumps(request_data), encoding="utf-8")

            self.invoke("register", "--request", str(request))

            first = json.loads((jobs / "JOB-001" / "manifest.json").read_text(encoding="utf-8"))
            second = json.loads((jobs / "JOB-002" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(first["input_identity"], second["input_identity"])
            self.assertTrue(second["duplicate_input"])
            self.assertEqual(second["duplicate_job_ids"], ["JOB-001"])
            self.assertNotEqual(first["source_pdf"], second["source_pdf"])

    def test_existing_incomplete_job_directory_is_a_conflict(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root)
            existing = jobs / "JOB-001"
            existing.mkdir()
            sentinel = existing / "user-data.txt"
            sentinel.write_text("preserve", encoding="utf-8")

            result = self.invoke("register", "--request", str(request), expected=4)

            self.assertEqual(json.loads(result.stdout)["code"], "incomplete_existing_job")
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve")
            self.assertEqual(list(existing.iterdir()), [sentinel])

    def test_symbolic_link_artifact_is_not_followed_on_replay(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root)
            self.invoke("register", "--request", str(request))
            manifest = jobs / "JOB-001" / "manifest.json"
            external_copy = root / "external-manifest.json"
            original = manifest.read_bytes()
            external_copy.write_bytes(original)
            manifest.unlink()
            try:
                manifest.symlink_to(external_copy)
            except OSError as error:
                self.skipTest(f"OS does not permit creating a test symlink: {type(error).__name__}")

            result = self.invoke("register", "--request", str(request), expected=4)

            self.assertEqual(json.loads(result.stdout)["code"], "incomplete_existing_job")
            self.assertEqual(external_copy.read_bytes(), original)

    def test_registration_inputs_and_outputs_match_the_published_schemas(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed; schema validation is an optional local check")
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            _, jobs, request, _ = self.prepare(root)
            policy_path = Path(json.loads(request.read_text(encoding="utf-8"))["policy_path"])
            self.invoke("register", "--request", str(request))
            paths = {
                "job_preflight_request": request,
                "job_policy": policy_path,
                "job_manifest": jobs / "JOB-001" / "manifest.json",
                "job_capabilities": jobs / "JOB-001" / "capabilities.json",
                "job_preflight_report": jobs / "JOB-001" / "preflight-report.json",
            }

            for schema_name, data_path in paths.items():
                with self.subTest(schema=schema_name):
                    schema_path = ROOT / "schemas" / f"{schema_name}.schema.json"
                    schema = json.loads(schema_path.read_text(encoding="utf-8"))
                    data = json.loads(data_path.read_text(encoding="utf-8"))
                    jsonschema.validate(data, schema)


if __name__ == "__main__":
    unittest.main()
