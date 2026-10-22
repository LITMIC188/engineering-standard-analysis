"""Public source advance and draft validation CLI behavior."""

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
ADVANCE = ROOT / "scripts" / "source_advance.py"
DOMAINS = ("pages", "chapters", "normative_annexes", "tables", "figures", "references")


class SourceAdvanceCliTests(unittest.TestCase):
    def invoke(self, args: list[str], expected: int) -> tuple[subprocess.CompletedProcess[str], dict]:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "scripts"), env.get("PYTHONPATH", "")])
        result = subprocess.run([sys.executable, "-X", "utf8", str(ADVANCE), *args], cwd=ROOT,
                                capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        evidence_dir = os.environ.get("ESA_TEST_EVIDENCE_DIR")
        if evidence_dir:
            evidence_path = Path(evidence_dir) / "cli-observations.log"
            with evidence_path.open("a", encoding="utf-8") as stream:
                stream.write(f"COMMAND: python -X utf8 scripts/source_advance.py {' '.join(args)}\n")
                stream.write(f"EXIT: {result.returncode}\nSTDOUT:\n{result.stdout}STDERR:\n{result.stderr}\n")
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result, json.loads(result.stdout)

    def prepare_pipeline(self, root: Path, *, pages_empty: bool = False,
                         risk_tier: str | None = "ordinary", include_annex: bool = False,
                         second_page: bool = False, miss_annex: bool = False,
                         execution_kind: str = "actual_local", omit_candidate_page: int | None = None,
                         page_only_scope: bool = False, input_kind: str = "synthetic",
                         second_execution_kind: str | None = None,
                         second_input_kind: str | None = None,
                         second_split_first_block: bool = False) -> tuple[Path, Path, Path, dict]:
        import importlib.util

        spec = importlib.util.spec_from_file_location("source_advance_preflight_fixture", ROOT / "tests" / "test_job_preflight_cli.py")
        assert spec is not None and spec.loader is not None
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        source, jobs, preflight_request, _ = fixture.JobPreflightCliTests().prepare(root)
        from reportlab.pdfgen import canvas

        pdf = canvas.Canvas(str(source), pagesize=(300, 300))
        pdf.drawString(30, 250, "1 Scope")
        pdf.drawString(30, 220, "This is a complete synthetic source page.")
        if include_annex:
            pdf.drawString(30, 190, "Annex A normative")
        pdf.showPage()
        if second_page:
            pdf.drawString(30, 250, "2 Requirements")
            pdf.drawString(30, 220, "This is a second synthetic source page.")
            pdf.showPage()
        pdf.save()
        register = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"),
                                   "register", "--request", str(preflight_request)], cwd=ROOT,
                                  capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(register.returncode, 0, register.stdout + register.stderr)
        manifest = jobs / "JOB-001" / "manifest.json"
        source_request = root / "text-request.json"
        source_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
            "stage_id": "text-001", "source_lang": "en", "input_kind": input_kind}), encoding="utf-8")
        extracted = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "source_text.py"),
                                     "--request", str(source_request)], cwd=ROOT,
                                    capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(extracted.returncode, 0, extracted.stdout + extracted.stderr)
        candidate_stage = jobs / "JOB-001" / "source-stages" / "text-001"
        candidate = json.loads((candidate_stage / "candidates.json").read_text(encoding="utf-8"))
        second_manifest_path: Path | None = None
        if second_execution_kind is not None:
            second_stage = candidate_stage.parent / "text-secondary"
            shutil.copytree(candidate_stage, second_stage)
            second_candidate_path = second_stage / "candidates.json"
            second_candidate = json.loads(second_candidate_path.read_text(encoding="utf-8"))
            second_candidate["producer"]["execution_kind"] = second_execution_kind
            if second_input_kind is not None:
                second_candidate["input_kind"] = second_input_kind
            if second_split_first_block:
                original = second_candidate["blocks"][0]
                lines = [line for line in original["original_text"].splitlines() if line.strip()]
                original["original_text"] = lines[0]
                extra = json.loads(json.dumps(original))
                extra["block_id"] = "B-" + hashlib.sha256((original["block_id"] + "-secondary-split").encode("utf-8")).hexdigest()[:20]
                extra["read_order"] = 2
                extra["original_text"] = "\n".join(lines[1:])
                second_candidate["blocks"].append(extra)
                for page in second_candidate["pages"]:
                    if page["pdf_page"] == original["source"]["pdf_page"]:
                        page["block_ids"].append(extra["block_id"])
            second_candidate_path.write_text(json.dumps(second_candidate, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            second_manifest_path = second_stage / "stage-manifest.json"
            second_record = json.loads(second_manifest_path.read_text(encoding="utf-8"))
            second_record["stage_id"] = "text-secondary"
            for output in second_record["outputs"]:
                output["sha256"] = hashlib.sha256((second_stage / output["path"]).read_bytes()).hexdigest()
            unsigned = {key: value for key, value in second_record.items() if key != "manifest_sha256"}
            encoded = json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            second_record["manifest_sha256"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            second_manifest_path.write_text(json.dumps(second_record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        if execution_kind != "actual_local" or omit_candidate_page is not None:
            if execution_kind != "actual_local":
                candidate["producer"]["execution_kind"] = execution_kind
            if omit_candidate_page is not None:
                candidate["pages"] = [page for page in candidate["pages"] if page["pdf_page"] != omit_candidate_page]
                candidate["blocks"] = [block for block in candidate["blocks"] if block["source"]["pdf_page"] != omit_candidate_page]
            candidate_path = candidate_stage / "candidates.json"
            candidate_path.write_text(json.dumps(candidate, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            stage_manifest_path = candidate_stage / "stage-manifest.json"
            stage_record = json.loads(stage_manifest_path.read_text(encoding="utf-8"))
            output = next(item for item in stage_record["outputs"] if item["path"] == "candidates.json")
            output["sha256"] = hashlib.sha256(candidate_path.read_bytes()).hexdigest()
            unsigned_record = {key: value for key, value in stage_record.items() if key != "manifest_sha256"}
            canonical_record = json.dumps(unsigned_record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            stage_record["manifest_sha256"] = hashlib.sha256(canonical_record.encode("utf-8")).hexdigest()
            stage_manifest_path.write_text(json.dumps(stage_record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
        source_sha = candidate["source"]["sha256"]
        domains: dict = {}
        page_items = []
        if not pages_empty:
            for page in candidate["pages"]:
                page_source = {"sha256": source_sha, "pdf_page": page["pdf_page"]}
                if not page_only_scope:
                    page_source["block_ids"] = page["block_ids"]
                page_items.append({"item_id": "I-" + hashlib.sha256(f"page-{page['pdf_page']}".encode()).hexdigest()[:20],
                    "kind": "pages", "label": f"Page {page['pdf_page']}", "source": page_source,
                    "status": "candidate", "evidence_refs": [f"page:{page['pdf_page']}"]})
        for domain in DOMAINS:
            items = page_items if domain == "pages" else []
            domains[domain] = {"status": "candidate" if items else "empty", "items": items}
        observed_inventory = json.loads((candidate_stage / "inventory.json").read_text(encoding="utf-8"))
        observed_chapters = [item for item in observed_inventory["domains"]["chapters"]["items"]
                             if item["status"] == "candidate"]
        if observed_chapters:
            domains["chapters"] = {"status": "candidate", "items": observed_chapters}
        if include_annex:
            block = candidate["blocks"][-1]
            domains["normative_annexes"] = {"status": "candidate", "items": [{"item_id": "I-" + hashlib.sha256(b"expected-annex-a").hexdigest()[:20], "kind": "normative_annexes",
                "label": "Annex Z normative" if miss_annex else "Annex A normative", "source": {"sha256": source_sha, "pdf_page": 1, "block_ids": [block["block_id"]]},
                "status": "candidate", "evidence_refs": [f"candidate-block:{block['block_id']}"]}]}
        expected_inventory = {"schema_version": "1.0", "job_id": candidate["job_id"], "input_identity": candidate["input_identity"],
            "standard_id": candidate["standard_id"], "edition": candidate["edition"], "source_sha256": source_sha, "domains": domains}
        expected_path = root / "expected.json"
        expected_path.write_text(json.dumps(expected_inventory), encoding="utf-8")
        risk_path = root / "risk-map.json"
        risk_blocks = [] if risk_tier is None else [{"block_id": block["block_id"], "risk_tier": risk_tier,
            "rationale": "synthetic routing fixture"} for block in candidate["blocks"]]
        risk_path.write_text(json.dumps({"schema_version": "1.0", "source_sha256": source_sha, "blocks": risk_blocks}), encoding="utf-8")
        review_request = root / "review-request.json"
        review_request_value = {"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": "review-001",
            "candidate_stage_manifest_path": str(candidate_stage / "stage-manifest.json"), "expected_inventory_path": str(expected_path),
            "risk_map_path": str(risk_path)}
        if second_manifest_path is not None:
            review_request_value["second_candidate_stage_manifest_path"] = str(second_manifest_path)
        review_request.write_text(json.dumps(review_request_value), encoding="utf-8")
        reviewed = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "source_review.py"),
                                   "--request", str(review_request)], cwd=ROOT,
                                  capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(reviewed.returncode, 0, reviewed.stdout + reviewed.stderr)
        review_stage = jobs / "JOB-001" / "source-stages" / "review-001"
        return manifest, candidate_stage / "stage-manifest.json", review_stage / "stage-manifest.json", candidate

    def advance(self, root: Path, manifest: Path, candidate_manifest: Path, review_manifest: Path,
                *, stage_id: str = "advance-001", allow_controlled_test: bool = False, expected: int = 0) -> tuple[Path, dict]:
        request = root / f"{stage_id}-request.json"
        request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest), "stage_id": stage_id,
            "candidate_stage_manifest_path": str(candidate_manifest), "review_stage_manifest_path": str(review_manifest),
            "allow_controlled_test": allow_controlled_test}), encoding="utf-8")
        _, response = self.invoke(["advance", "--request", str(request)], expected)
        stage = manifest.parent / "source-stages" / stage_id
        return stage, response

    def test_one_page_ordinary_source_can_be_consumed_as_unreviewed_draft(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(root)
            stage, response = self.advance(root, manifest, candidate_manifest, review_manifest)
            try:
                import jsonschema
            except ImportError:
                self.skipTest("jsonschema is unavailable for this optional schema check")
            advance_request_path = root / "advance-001-request.json"
            advance_schema = json.loads((ROOT / "schemas" / "source_advance_request.schema.json").read_text(encoding="utf-8"))
            jsonschema.validate(json.loads(advance_request_path.read_text(encoding="utf-8")), advance_schema)
            self.assertEqual(response["status"], "complete")
            snapshot = json.loads((stage / "machine-snapshot.json").read_text(encoding="utf-8"))
            draft = json.loads((stage / "draft-input.json").read_text(encoding="utf-8"))
            self.assertEqual(snapshot["machine_validation"], "pass")
            self.assertEqual(snapshot["candidate_stage_id"], "text-001")
            self.assertEqual(snapshot["human_review_status"], "unreviewed")
            self.assertEqual(snapshot["review_status"], "draft")
            self.assertFalse(snapshot["source_complete"])
            self.assertEqual(draft["ready_for_draft"], [block["block_id"] for block in candidate["blocks"]])
            for schema_name, artifact in (("source_machine_snapshot", stage / "machine-snapshot.json"),
                                          ("source_draft_input", stage / "draft-input.json"),
                                          ("source_stage_manifest", stage / "stage-manifest.json")):
                schema = json.loads((ROOT / "schemas" / f"{schema_name}.schema.json").read_text(encoding="utf-8"))
                jsonschema.validate(json.loads(artifact.read_text(encoding="utf-8")), schema)
            request = root / "validate-request.json"
            request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_manifest_path": str(stage / "stage-manifest.json")}), encoding="utf-8")
            validate_schema = json.loads((ROOT / "schemas" / "source_advance_validate_request.schema.json").read_text(encoding="utf-8"))
            jsonschema.validate(json.loads(request.read_text(encoding="utf-8")), validate_schema)
            _, validated = self.invoke(["validate", "--request", str(request)], 0)
            self.assertEqual(validated["ready_for_draft"], draft["ready_for_draft"])

    def test_empty_page_scope_does_not_release_unscoped_candidate_blocks(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(root, pages_empty=True)
            stage, response = self.advance(root, manifest, candidate_manifest, review_manifest, expected=2)
            self.assertEqual(response["status"], "blocked")
            snapshot = json.loads((stage / "machine-snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(snapshot["machine_validation"], "blocked")
            self.assertEqual(snapshot["releasable_block_ids"], [])
            self.assertEqual(set(snapshot["blocked_block_ids"]), {block["block_id"] for block in candidate["blocks"]})

    def test_page_only_expected_inventory_releases_candidates_on_that_page(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(root, page_only_scope=True)
            stage, response = self.advance(root, manifest, candidate_manifest, review_manifest)
            draft = json.loads((stage / "draft-input.json").read_text(encoding="utf-8"))
            self.assertEqual(response["status"], "complete")
            self.assertEqual(draft["ready_for_draft"], [block["block_id"] for block in candidate["blocks"]])

    def test_open_card_blocks_its_page_while_an_independent_page_can_advance(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(
                root, include_annex=True, second_page=True, miss_annex=True)
            stage, response = self.advance(root, manifest, candidate_manifest, review_manifest)
            snapshot = json.loads((stage / "machine-snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(response["status"], "complete")
            self.assertEqual(snapshot["machine_validation"], "partial")
            page1_id = next(block["block_id"] for block in candidate["blocks"] if block["source"]["pdf_page"] == 1)
            page2_id = next(block["block_id"] for block in candidate["blocks"] if block["source"]["pdf_page"] == 2)
            self.assertEqual(snapshot["blocked_block_ids"], [page1_id])
            self.assertEqual(snapshot["releasable_block_ids"], [page2_id])

    def test_missing_registered_page_blocks_all_otherwise_ordinary_pages(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(
                root, second_page=True, omit_candidate_page=1)
            stage, response = self.advance(root, manifest, candidate_manifest, review_manifest, expected=2)
            snapshot = json.loads((stage / "machine-snapshot.json").read_text(encoding="utf-8"))
            self.assertEqual(response["status"], "blocked")
            self.assertEqual(snapshot["machine_validation"], "blocked")
            self.assertEqual(snapshot["releasable_block_ids"], [])
            self.assertEqual(snapshot["blocked_block_ids"], [block["block_id"] for block in candidate["blocks"]])
            self.assertTrue(any(item["code"] == "global_open_review_card" for item in snapshot["global_blockers"]))

    def test_unmapped_or_safety_critical_blocks_do_not_auto_release(self) -> None:
        for tier in (None, "safety_critical"):
            with self.subTest(risk_tier=tier), tempfile.TemporaryDirectory(dir=ROOT) as temporary:
                root = Path(temporary)
                manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(root, risk_tier=tier)
                stage, response = self.advance(root, manifest, candidate_manifest, review_manifest, expected=2)
                snapshot = json.loads((stage / "machine-snapshot.json").read_text(encoding="utf-8"))
                self.assertEqual(response["status"], "blocked")
                self.assertEqual(snapshot["releasable_block_ids"], [])
                self.assertEqual(set(snapshot["blocked_block_ids"]), {block["block_id"] for block in candidate["blocks"]})

    def test_controlled_candidate_requires_explicit_synthetic_test_consumption(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(root, execution_kind="controlled_test")
            blocked_stage, blocked_response = self.advance(root, manifest, candidate_manifest, review_manifest,
                                                           stage_id="advance-default-test", expected=2)
            self.assertEqual(blocked_response["status"], "blocked")
            self.assertEqual(json.loads((blocked_stage / "draft-input.json").read_text(encoding="utf-8"))["ready_for_draft"], [])
            test_stage, response = self.advance(root, manifest, candidate_manifest, review_manifest,
                                                stage_id="advance-explicit-test", allow_controlled_test=True)
            draft = json.loads((test_stage / "draft-input.json").read_text(encoding="utf-8"))
            self.assertEqual(response["status"], "complete")
            self.assertTrue(draft["test_only"])
            validate_request = root / "validate-blocked-controlled.json"
            validate_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_manifest_path": str(blocked_stage / "stage-manifest.json")}), encoding="utf-8")
            _, blocked_validation = self.invoke(["validate", "--request", str(validate_request)], 2)
            self.assertEqual(blocked_validation["code"], "machine_validation_blocked")
            explicit_validation = root / "validate-explicit-controlled.json"
            explicit_validation.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_manifest_path": str(test_stage / "stage-manifest.json")}), encoding="utf-8")
            _, allowed_validation = self.invoke(["validate", "--request", str(explicit_validation)], 0)
            self.assertEqual(allowed_validation["ready_for_draft"], draft["ready_for_draft"])
            self.assertEqual(draft["ready_for_draft"], [block["block_id"] for block in candidate["blocks"]])

    def test_secondary_controlled_candidate_controls_test_only_and_explicit_authorization(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(
                root, second_execution_kind="controlled_test")
            blocked_stage, blocked_response = self.advance(root, manifest, candidate_manifest, review_manifest,
                                                           stage_id="advance-secondary-default", expected=2)
            blocked_snapshot = json.loads((blocked_stage / "machine-snapshot.json").read_text(encoding="utf-8"))
            blocked_draft = json.loads((blocked_stage / "draft-input.json").read_text(encoding="utf-8"))
            self.assertEqual(blocked_response["status"], "blocked")
            self.assertEqual(blocked_snapshot["execution_kind"], "controlled_test")
            self.assertEqual(blocked_draft["execution_kind"], "controlled_test")
            self.assertTrue(blocked_draft["test_only"])
            self.assertEqual(blocked_draft["ready_for_draft"], [])
            allowed_stage, allowed_response = self.advance(root, manifest, candidate_manifest, review_manifest,
                                                           stage_id="advance-secondary-explicit", allow_controlled_test=True)
            allowed_draft = json.loads((allowed_stage / "draft-input.json").read_text(encoding="utf-8"))
            self.assertEqual(allowed_response["status"], "complete")
            self.assertTrue(allowed_draft["test_only"])
            self.assertEqual(allowed_draft["ready_for_draft"], [block["block_id"] for block in candidate["blocks"]])

    def test_secondary_controlled_alignment_card_stays_page_local_for_authorized_test_draft(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(
                root, second_page=True, second_execution_kind="controlled_test", second_split_first_block=True)
            stage, response = self.advance(root, manifest, candidate_manifest, review_manifest,
                                           stage_id="advance-secondary-partial", allow_controlled_test=True)
            snapshot = json.loads((stage / "machine-snapshot.json").read_text(encoding="utf-8"))
            draft = json.loads((stage / "draft-input.json").read_text(encoding="utf-8"))
            page1_id = next(block["block_id"] for block in candidate["blocks"] if block["source"]["pdf_page"] == 1)
            page2_id = next(block["block_id"] for block in candidate["blocks"] if block["source"]["pdf_page"] == 2)
            self.assertEqual(response["status"], "complete")
            self.assertEqual(snapshot["machine_validation"], "partial")
            self.assertEqual(snapshot["blocked_block_ids"], [page1_id])
            self.assertEqual(snapshot["releasable_block_ids"], [page2_id])
            self.assertEqual(snapshot["execution_kind"], "controlled_test")
            self.assertTrue(draft["test_only"])

    def test_validate_recomputes_release_and_rejects_tampered_snapshot(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, candidate = self.prepare_pipeline(root)
            stage, _ = self.advance(root, manifest, candidate_manifest, review_manifest)
            snapshot_path = stage / "machine-snapshot.json"
            snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            snapshot["releasable_block_ids"] = []
            snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            stage_manifest_path = stage / "stage-manifest.json"
            stage_manifest = json.loads(stage_manifest_path.read_text(encoding="utf-8"))
            snapshot_output = next(item for item in stage_manifest["outputs"] if item["path"] == "machine-snapshot.json")
            snapshot_output["sha256"] = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
            unsigned = {key: value for key, value in stage_manifest.items() if key != "manifest_sha256"}
            encoded = json.dumps(unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            stage_manifest["manifest_sha256"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            stage_manifest_path.write_text(json.dumps(stage_manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            request = root / "validate-tampered-request.json"
            request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_manifest_path": str(stage / "stage-manifest.json")}), encoding="utf-8")
            _, response = self.invoke(["validate", "--request", str(request)], 4)
            self.assertEqual(response["code"], "snapshot_recomputation_mismatch")

    def test_idempotent_advance_recomputes_instead_of_trusting_rehashed_scope(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, _ = self.prepare_pipeline(root)
            stage, _ = self.advance(root, manifest, candidate_manifest, review_manifest)
            for name in ("machine-snapshot.json", "draft-input.json"):
                path = stage / name
                value = json.loads(path.read_text(encoding="utf-8"))
                field = "releasable_block_ids" if name == "machine-snapshot.json" else "ready_for_draft"
                value[field] = ["B-ffffffffffffffffffff"]
                path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            stage_manifest_path = stage / "stage-manifest.json"
            stage_record = json.loads(stage_manifest_path.read_text(encoding="utf-8"))
            for output in stage_record["outputs"]:
                output["sha256"] = hashlib.sha256((stage / output["path"]).read_bytes()).hexdigest()
            unsigned_record = {key: value for key, value in stage_record.items() if key != "manifest_sha256"}
            canonical_record = json.dumps(unsigned_record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            stage_record["manifest_sha256"] = hashlib.sha256(canonical_record.encode("utf-8")).hexdigest()
            stage_manifest_path.write_text(json.dumps(stage_record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
            _, response = self.advance(root, manifest, candidate_manifest, review_manifest, expected=4)
            self.assertEqual(response["code"], "snapshot_recomputation_mismatch")

    def test_validate_rejects_source_drift_without_changing_committed_snapshot(self) -> None:
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = Path(temporary)
            manifest, candidate_manifest, review_manifest, _ = self.prepare_pipeline(root)
            stage, _ = self.advance(root, manifest, candidate_manifest, review_manifest)
            snapshot_path = stage / "machine-snapshot.json"
            before = snapshot_path.read_bytes()
            source_path = Path(json.loads(manifest.read_text(encoding="utf-8"))["source_pdf"])
            original_source = source_path.read_bytes()
            source_path.write_bytes(original_source + b" drift")
            request = root / "validate-drift-request.json"
            request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_manifest_path": str(stage / "stage-manifest.json")}), encoding="utf-8")
            _, response = self.invoke(["validate", "--request", str(request)], 4)
            self.assertEqual(response["status"], "conflict")
            self.assertEqual(source_path.read_bytes(), original_source + b" drift")
            self.assertEqual(snapshot_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
