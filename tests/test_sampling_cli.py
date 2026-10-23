"""Public CLI contract for complete-population sampling plans."""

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
CLI = ROOT / "scripts" / "sampling.py"
FIXTURE_SPEC = importlib.util.spec_from_file_location("source_text_fixtures", ROOT / "tests" / "test_source_text_cli.py")
assert FIXTURE_SPEC and FIXTURE_SPEC.loader
text_fixture = importlib.util.module_from_spec(FIXTURE_SPEC)
FIXTURE_SPEC.loader.exec_module(text_fixture)
REVIEW_SPEC = importlib.util.spec_from_file_location("source_review_fixtures", ROOT / "tests" / "test_source_review_cli.py")
assert REVIEW_SPEC and REVIEW_SPEC.loader
review_fixture = importlib.util.module_from_spec(REVIEW_SPEC)
REVIEW_SPEC.loader.exec_module(review_fixture)


class SamplingCliTests(unittest.TestCase):
    def test_unknown_risk_override_fields_are_rejected_at_the_cli_boundary(self) -> None:
        request = ROOT / "tests" / "fixtures" / "invalid_sampling_request.json"
        result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "plan", "--request", str(request)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["code"], "invalid_request_schema")

    def prepare_reviewed_source(self, root: Path, count: int, *, with_risk: bool = True, source_lang: str = "en",
                                split_first_block: bool = False) -> tuple[Path, Path, Path]:
        helper = text_fixture.SourceTextCliTests()
        source, jobs, preflight_request, _ = review_fixture.job_fixture.JobPreflightCliTests().prepare(root)
        from reportlab.pdfgen import canvas
        writer = canvas.Canvas(str(source), pagesize=(300, 300))
        for page in range(count):
            if page == 0:
                writer.drawString(30, 250, "1 Scope")
            writer.drawString(30, 220, "Ordinary synthetic clause for sampling.")
            writer.showPage()
        writer.save()
        preflight = jobs / "JOB-001" / "manifest.json"
        registered = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "job_preflight.py"),
            "register", "--request", str(preflight_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(registered.returncode, 0, registered.stdout + registered.stderr)
        request = root / "source-request.json"
        request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(preflight),
            "stage_id":"text-sampling", "source_lang":source_lang, "input_kind":"synthetic"}), encoding="utf-8")
        result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "source_text.py"),
            "--request", str(request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        stage = jobs / "JOB-001" / "source-stages" / "text-sampling"
        candidate_manifest = stage / "stage-manifest.json"
        candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
        if split_first_block:
            candidate_manifest = review_fixture.SourceReviewCliTests().controlled_candidate_stage(
                candidate_manifest, "text-sampling-split", ["1 Scope\nOrdinary block", ""], split_first_block=True)
            stage = candidate_manifest.parent
            candidates = json.loads((stage / "candidates.json").read_text(encoding="utf-8"))
            inventory_path = stage / "inventory.json"
            inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
            page_ids = next(page["block_ids"] for page in candidates["pages"] if page["pdf_page"] == 1)
            for item in inventory["domains"]["pages"]["items"]:
                if item["source"].get("pdf_page") == 1:
                    item["source"]["block_ids"] = page_ids
            inventory_path.write_text(json.dumps(inventory, ensure_ascii=False, sort_keys=True, separators=(",", ":"))+"\n", encoding="utf-8")
            review_fixture.SourceReviewCliTests().rewrite_stage_outputs(candidate_manifest)
        risk_path = root / "risk.json"
        if with_risk:
            risk_path.write_text(json.dumps({"schema_version":"1.0", "source_sha256":candidates["source"]["sha256"],
                "blocks":[{"block_id":b["block_id"], "risk_tier":"unknown" if split_first_block and b is candidates["blocks"][-1] else "ordinary",
                           "rationale":"Reviewed as ordinary or conservatively unknown for the controlled fixture."}
                           for b in candidates["blocks"]]}), encoding="utf-8")
        inv = json.loads((stage / "inventory.json").read_text(encoding="utf-8"))
        inv = {"schema_version":"1.0", "job_id":candidates["job_id"], "input_identity":candidates["input_identity"],
            "standard_id":candidates["standard_id"], "edition":candidates["edition"],
            "source_sha256":candidates["source"]["sha256"], "domains":inv["domains"]}
        for name, domain in inv["domains"].items():
            if domain["status"] == "candidate_scan_only":
                domain["status"] = "candidate"
            if name not in {"pages", "chapters"}:
                domain["status"] = "empty"
                domain["items"] = []
        inv_path = root / "expected.json"
        inv_path.write_text(json.dumps(inv), encoding="utf-8")
        review_request = root / "review-request.json"
        review_payload = {"schema_version":"1.0", "manifest_path":str(preflight), "stage_id":"review-sampling",
            "candidate_stage_manifest_path":str(candidate_manifest), "expected_inventory_path":str(inv_path)}
        if with_risk:
            review_payload["risk_map_path"] = str(risk_path)
        review_request.write_text(json.dumps(review_payload), encoding="utf-8")
        result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "source_review.py"), "--request", str(review_request)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return preflight, candidate_manifest, stage.parent / "review-sampling" / "stage-manifest.json"

    def invoke(self, root: Path, manifest: Path, candidate: Path, review: Path, stage_id: str = "sample",
               *, stage_kind: str = "source", articles: Path | None = None,
               requirements_stages: list[Path] | None = None,
               semantic_stages: list[Path] | None = None,
               risk_overrides: list[dict] | None = None) -> tuple[dict, Path]:
        request_path = root / f"{stage_id}-request.json"
        payload = {"schema_version":"1.0", "manifest_path":str(manifest), "stage_id":stage_id,
            "stage_kind":stage_kind, "seed":"fixed-seed", "candidate_stage_manifest_path":str(candidate),
            "source_review_stage_manifest_path":str(review), "allow_controlled_test":True}
        if articles:
            payload["articles_stage_manifest_path"] = str(articles)
        if requirements_stages is not None:
            payload["requirements_stage_manifest_paths"] = [str(path) for path in requirements_stages]
        if semantic_stages is not None:
            payload["semantic_stage_manifest_paths"] = [str(path) for path in semantic_stages]
        if risk_overrides is not None:
            payload["risk_overrides"] = risk_overrides
        request_path.write_text(json.dumps(payload), encoding="utf-8")
        result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "plan", "--request", str(request_path)],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        return payload, manifest.parent / "workflow-stages" / stage_id

    def prepare_chinese_articles(self, root: Path) -> tuple[Path, Path, Path, Path]:
        manifest, candidate, review = self.prepare_reviewed_source(root, 3, source_lang="zh")
        advance_request = root / "advance-request.json"
        advance_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest),
            "stage_id":"advance-sampling", "candidate_stage_manifest_path":str(candidate),
            "review_stage_manifest_path":str(review), "allow_controlled_test":True}), encoding="utf-8")
        advanced = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "source_advance.py"),
            "advance", "--request", str(advance_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(advanced.returncode, 0, advanced.stdout + advanced.stderr)
        advance = manifest.parent / "source-stages" / "advance-sampling" / "stage-manifest.json"
        draft_request = root / "draft-request.json"
        draft_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest),
            "stage_id":"articles-sampling", "candidate_stage_manifest_path":str(candidate),
            "source_advance_manifest_path":str(advance), "translation_stage_manifest_paths":[],
            "expected_block_ids":json.loads((manifest.parent / "source-stages" / "advance-sampling" / "draft-input.json").read_text(encoding="utf-8"))["ready_for_draft"],
            "allow_controlled_test":True}), encoding="utf-8")
        drafted = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / "draft_articles.py"),
            "build", "--request", str(draft_request)], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(drafted.returncode, 0, drafted.stdout + drafted.stderr)
        articles = manifest.parent / "workflow-stages" / "articles-sampling" / "stage-manifest.json"
        return manifest, candidate, review, articles

    def load_typed_stage(self, stage_manifest: Path) -> dict:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "scripts") + os.pathsep + env.get("PYTHONPATH", "")
        code = ("import json,sys; from pathlib import Path; from sampling import load_sampling_stage; "
                "v=load_sampling_stage(Path(sys.argv[1]), allow_controlled_test=True); "
                "print(json.dumps({'plan':v['plan'],'source_identity':v['source_identity'],'test_only':v['test_only']}))")
        result = subprocess.run([sys.executable, "-X", "utf8", "-c", code,
            str(stage_manifest)], cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def attempt_typed_stage(self, stage_manifest: Path, *, allow_controlled_test: bool) -> dict:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "scripts") + os.pathsep + env.get("PYTHONPATH", "")
        code = ("import json,sys; from pathlib import Path; from sampling import load_sampling_stage; "
                "from workflow_contract import WorkflowError; "
                "\ntry: load_sampling_stage(Path(sys.argv[1]), allow_controlled_test=" + repr(allow_controlled_test) + "); print(json.dumps({'accepted':True}))"
                "\nexcept WorkflowError as error: print(json.dumps({'code':error.code}))")
        result = subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(stage_manifest)],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_full_source_population_and_single_stratum_targets_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, candidate, review = self.prepare_reviewed_source(root, 55)
            _, stage = self.invoke(root, manifest, candidate, review)
            plan = json.loads((stage / "sampling-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["N"], 55)
            self.assertEqual(plan["base_n"], 10)
            cards = json.loads((review.parent / "cards.json").read_text(encoding="utf-8"))["cards"]
            self.assertEqual(plan["ordinary_target"], 10, repr([(c["category"],c["source_locations"],c["reason"]) for c in cards[:4]]))
            self.assertEqual(len(plan["ordinary_sample_ids"]), 10)
            self.assertEqual(plan["mandatory_review_ids"], [])
            self.assertEqual(len(plan["population"]), 55)
            self.assertEqual(plan["input_kind"], "synthetic")
            self.assertEqual(plan["execution_kind"], "actual_local")
            self.assertEqual(plan["evidence_kind"], "test_only")
            self.assertTrue(plan["test_only"])
            loaded = self.load_typed_stage(stage / "stage-manifest.json")
            self.assertEqual(loaded["source_identity"]["source_sha256"], plan["source_sha256"])
            self.assertEqual(loaded["plan"], plan)
            self.assertTrue(loaded["test_only"])

    def test_synthetic_sampling_stage_requires_explicit_consumer_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, candidate, review = self.prepare_reviewed_source(root, 9)
            _, stage = self.invoke(root, manifest, candidate, review, "consumer-policy")
            stage_manifest = stage / "stage-manifest.json"
            self.assertEqual(self.attempt_typed_stage(stage_manifest, allow_controlled_test=False),
                             {"code":"controlled_test_forbidden"})
            self.assertEqual(self.attempt_typed_stage(stage_manifest, allow_controlled_test=True),
                             {"accepted":True})

    def test_actual_user_provided_sampling_stage_remains_consumable_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            helper = review_fixture.SourceReviewCliTests()
            manifest, candidate, _, candidate_data = helper.candidate_stage(root, input_kind="user_provided")
            _, review_dir = helper.run_review(root, "consumer-policy-review", manifest, candidate,
                                              candidate_data, exit_code=0)
            _, stage = self.invoke(root, manifest, candidate, review_dir / "stage-manifest.json", "actual-consumer-policy")
            plan = json.loads((stage / "sampling-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["input_kind"], "user_provided")
            self.assertEqual(plan["execution_kind"], "actual_local")
            self.assertFalse(plan["test_only"])
            self.assertEqual(self.attempt_typed_stage(stage / "stage-manifest.json", allow_controlled_test=False),
                             {"accepted":True})

    def test_unmapped_risk_evidence_cannot_be_downgraded_by_caller(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, candidate, review = self.prepare_reviewed_source(root, 9, with_risk=False)
            # Caller assertions cannot turn missing upstream risk evidence into ordinary risk.
            req = root / "request.json"
            req.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest), "stage_id":"unknown-risk",
                "stage_kind":"source", "seed":"s", "candidate_stage_manifest_path":str(candidate),
                "source_review_stage_manifest_path":str(review), "allow_controlled_test":True,
                "risk_overrides":[{"pdf_page":1,"risk_tier":"ordinary"}]}), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "plan", "--request", str(req)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            stage = manifest.parent / "workflow-stages" / "unknown-risk"
            plan = json.loads((stage / "sampling-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["ordinary_population_count"], 0)
            self.assertEqual(plan["mandatory_review_ids"], [f"page:{page}" for page in range(1, 10)])

    def test_unknown_block_risk_keeps_its_whole_page_mandatory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, candidate, review = self.prepare_reviewed_source(root, 1, split_first_block=True)
            _, stage = self.invoke(root, manifest, candidate, review, "unknown-on-page",
                                   risk_overrides=[{"pdf_page":1,"risk_tier":"ordinary"}])
            plan = json.loads((stage / "sampling-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["N"], 1)
            self.assertEqual(plan["mandatory_review_ids"], ["page:1"])
            self.assertEqual(plan["ordinary_sample_ids"], [])

    def test_unreconstructed_control_events_block_sampling(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, candidate, review = self.prepare_reviewed_source(root, 9)
            control_dir = manifest.parent / "control-events"
            control_dir.mkdir()
            (control_dir / "event.json").write_text("{}", encoding="utf-8")
            request_path = root / "control-request.json"
            request_path.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest), "stage_id":"control-blocked",
                "stage_kind":"source", "seed":"s", "candidate_stage_manifest_path":str(candidate),
                "source_review_stage_manifest_path":str(review), "allow_controlled_test":True}), encoding="utf-8")
            result = subprocess.run([sys.executable, "-X", "utf8", str(CLI), "plan", "--request", str(request_path)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["code"], "control_chain_unsupported")

    def test_chinese_translation_population_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, candidate, review, articles = self.prepare_chinese_articles(root)
            _, stage = self.invoke(root, manifest, candidate, review, "translation-empty", stage_kind="translation", articles=articles)
            plan = json.loads((stage / "sampling-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["N"], 0)
            self.assertEqual(plan["base_n"], 0)
            self.assertEqual(plan["ordinary_sample_ids"], [])
            self.assertEqual(self.load_typed_stage(stage / "stage-manifest.json")["plan"]["N"], 0)

    def test_unresolved_semantic_stage_makes_bound_pages_mandatory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, candidate, review, articles = self.prepare_chinese_articles(root)
            block_ids = [row["block_id"] for row in json.loads((articles.parent / "translation-report.json").read_text(encoding="utf-8"))["blocks"]]
            task_request = root / "semantic-export.json"
            task_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest),
                "stage_id":"semantic-sampling-export", "articles_stage_manifest_path":str(articles),
                "block_ids":block_ids, "context_block_ids":[], "task_id":"sampling-semantic-task",
                "expected_producer":{"model":"fixture-model","effort":"medium","role":"reviewer"},
                "allow_controlled_test":True}), encoding="utf-8")
            semantic_cli = ROOT / "scripts" / "semantic_review.py"
            exported = subprocess.run([sys.executable, "-X", "utf8", str(semantic_cli), "export", "--request", str(task_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(exported.returncode, 0, exported.stdout + exported.stderr)
            task_dir = manifest.parent / "workflow-stages" / "semantic-sampling-export"
            task = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
            result_path = root / "semantic-result.json"
            result_path.write_text(json.dumps({"schema_version":"1.0", "task_id":task["task_id"],
                "task_kind":"semantic_review", "request_sha256":task["request_sha256"],
                "input_sha256":task["input_sha256"],
                "producer":{"execution_kind":"controlled_test","model":"fixture-model","effort":"medium","task_ref":"fixture:unresolved"},
                "result":{"blocks":[{"block_id":block_id,"status":"checked","findings":[]} for block_id in block_ids]},
                "evidence_refs":[]}), encoding="utf-8")
            import_request = root / "semantic-import.json"
            import_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest),
                "stage_id":"semantic-sampling-import", "task_stage_manifest_path":str(task_dir / "stage-manifest.json"),
                "result_path":str(result_path), "attempt_id":"sampling-unresolved", "allow_controlled_test":True}), encoding="utf-8")
            imported = subprocess.run([sys.executable, "-X", "utf8", str(semantic_cli), "import", "--request", str(import_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(imported.returncode, 0, imported.stdout + imported.stderr)
            semantic_stage = manifest.parent / "workflow-stages" / "semantic-sampling-import" / "stage-manifest.json"
            _, sampling_stage = self.invoke(root, manifest, candidate, review, "semantic-risk-sample",
                semantic_stages=[semantic_stage])
            plan = json.loads((sampling_stage / "sampling-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["mandatory_review_ids"], [f"page:{page}" for page in range(1, 4)])
            typed = self.load_typed_stage(sampling_stage / "stage-manifest.json")
            self.assertTrue(typed["test_only"])

    def test_validated_requirements_risk_upgrades_page_and_typed_loader_recomputes_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest, candidate, review = self.prepare_reviewed_source(root, 9)
            source_cli = ROOT / "scripts" / "source_advance.py"
            advance_request = root / "advance.json"
            advance_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest),
                "stage_id":"sampling-requirements-advance", "candidate_stage_manifest_path":str(candidate),
                "review_stage_manifest_path":str(review), "allow_controlled_test":True}), encoding="utf-8")
            advanced = subprocess.run([sys.executable, "-X", "utf8", str(source_cli), "advance", "--request", str(advance_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(advanced.returncode, 0, advanced.stdout + advanced.stderr)
            advance = manifest.parent / "source-stages" / "sampling-requirements-advance" / "stage-manifest.json"
            candidate_data = json.loads((candidate.parent / "candidates.json").read_text(encoding="utf-8"))
            block = candidate_data["blocks"][0]
            requirement_cli = ROOT / "scripts" / "requirements_draft.py"
            export_request = root / "requirements-export.json"
            export_request.write_text(json.dumps({"schema_version":"1.0", "manifest_path":str(manifest),
                "stage_id":"sampling-requirements-export", "source_advance_manifest_path":str(advance),
                "candidate_stage_manifest_path":str(candidate), "block_ids":[block["block_id"]],
                "task_id":"sampling-requirements-task", "task_kind":"requirements", "source_mode":"ready",
                "expected_producer":{"model":"fixture-model","effort":"medium","role":"extractor"},
                "allow_controlled_test":True}), encoding="utf-8")
            exported = subprocess.run([sys.executable, "-X", "utf8", str(requirement_cli), "export", "--request", str(export_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(exported.returncode, 0, exported.stdout + exported.stderr)
            task_dir = manifest.parent / "workflow-stages" / "sampling-requirements-export"
            task = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
            span = {"block_id":block["block_id"],"start":0,"end":1,"quote":block["original_text"][:1]}
            result_body = {"requirements":[{"block_id":block["block_id"],"source_spans":[span],
                "summary":"A safety-critical sampling fixture requirement.","requirement_level":"mandatory",
                "applicability":"applicable","fields":[{"name":"limit","source_spans":[span]}],
                "risk_tier":"safety_critical","rationale":"Fixture obligation is marked safety critical.",
                "topic_id":"topic-sampling","test_item_ids":["item-sampling"]}]}
            sys.path.insert(0, str(ROOT / "scripts"))
            from job_contract import canonical_json
            digest = hashlib.sha256(canonical_json(result_body)).hexdigest()
            raw = {"task_ref":"codex-agent:requirements-fixture","turn_or_call_id":"sampling-call","model":"fixture-model",
                "effort":"medium","task_id":task["task_id"],"task_kind":"requirements",
                "request_sha256":task["request_sha256"],"result_content_sha256":digest,"evidence_kind":"test_only"}
            raw_path = root / "requirements-raw.json"
            raw_path.write_bytes(canonical_json(raw))
            trace = {"schema_version":"1.0","capture_method":"codex_subagent_tool",**raw,
                "captured_at":"2026-10-23T00:00:00Z","raw_record":{"path":str(raw_path),"sha256":hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
            trace_path = root / "requirements-trace.json"
            trace_path.write_bytes(canonical_json(trace))
            result = {"schema_version":"1.0","task_id":task["task_id"],"task_kind":"requirements",
                "request_sha256":task["request_sha256"],"input_sha256":task["input_sha256"],
                "producer":{"execution_kind":"controlled_test","model":"fixture-model","effort":"medium","task_ref":raw["task_ref"]},
                "result":result_body,"evidence_refs":[{"kind":"codex_task_trace","path":str(trace_path),
                    "sha256":hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}
            result_path = root / "requirements-result.json"
            result_path.write_bytes(canonical_json(result))
            import_request = root / "requirements-import.json"
            import_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),
                "stage_id":"sampling-requirements-import","task_stage_manifest_path":str(task_dir / "stage-manifest.json"),
                "result_path":str(result_path),"attempt_id":"sampling-requirements-attempt","allow_controlled_test":True}), encoding="utf-8")
            imported = subprocess.run([sys.executable, "-X", "utf8", str(requirement_cli), "import", "--request", str(import_request)],
                cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(imported.returncode, 0, imported.stdout + imported.stderr)
            requirements_stage = manifest.parent / "workflow-stages" / "sampling-requirements-import" / "stage-manifest.json"
            _, sampling_stage = self.invoke(root, manifest, candidate, review, "requirements-risk-sample",
                requirements_stages=[requirements_stage])
            plan = json.loads((sampling_stage / "sampling-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["mandatory_review_ids"], ["page:1"])
            typed = self.load_typed_stage(sampling_stage / "stage-manifest.json")
            self.assertTrue(typed["test_only"])
            self.assertEqual(typed["plan"], plan)

    def test_ten_and_760_item_populations_use_the_frozen_rounding_rule(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for count, expected in ((10, 10), (760, 38)):
                case = root / str(count)
                case.mkdir()
                manifest, candidate, review = self.prepare_reviewed_source(case, count)
                _, stage = self.invoke(case, manifest, candidate, review, f"sample-{count}")
                plan = json.loads((stage / "sampling-plan.json").read_text(encoding="utf-8"))
                self.assertEqual(plan["N"], count)
                self.assertEqual(plan["base_n"], expected)
                self.assertEqual(plan["ordinary_target"], expected)


if __name__ == "__main__":
    unittest.main()
