"""Public file and CLI contract for Obsidian audit staging bundles."""

from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "audit_bundle.py"


class AuditBundleCliTests(unittest.TestCase):
    def invoke(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-X", "utf8", str(CLI), *args], cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8")

    def test_render_is_a_public_cli_command(self) -> None:
        result = self.invoke("render", "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--request", result.stdout)

    def test_unknown_request_fields_are_rejected(self) -> None:
        result = self.invoke("render", "--request", str(ROOT / "tests/fixtures/audit_bundle_invalid_request.json"))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["code"], "invalid_request_schema")

    def test_evaluation_only_articles_are_rejected_before_bundle_staging(self) -> None:
        sys.path.insert(0, str(ROOT / "scripts"))
        from tests.evaluation_fixtures import prepare_evaluation_articles
        from tests.test_sampling_cli import SamplingCliTests

        with tempfile.TemporaryDirectory(prefix="esa-audit-evaluation-") as temporary:
            root = Path(temporary)
            evaluation = prepare_evaluation_articles(root)
            manifest = evaluation["manifest"]
            article_stage = evaluation["articles_stage_manifest_path"]
            requirements_stage = evaluation["requirements_stage_manifest_path"]
            article_report = json.loads((article_stage.parent / "translation-report.json").read_text(encoding="utf-8"))
            self.assertTrue(article_report["evaluation_only"])
            self.assertEqual(article_report["source_status"], "source_pending_review")
            self.assertFalse(article_report["pass_eligible"])
            self.assertFalse(article_report["human_reviewed"])
            advance_manifest = evaluation["source_advance_stage_manifest_path"]
            source_advance = json.loads(advance_manifest.read_text(encoding="utf-8"))
            review_stage = Path(next(item["path"] for item in source_advance["inputs"]
                                     if item["role"] == "review_stage_manifest"))
            sampling_response, sampling_dir = SamplingCliTests().invoke(
                root, manifest, evaluation["candidate_stage_manifest_path"], review_stage,
                "sample-evaluation-ordinary", requirements_stages=[requirements_stage])
            self.assertEqual(sampling_response["status"], "complete")

            request = root / "evaluation-bundle-request.json"
            request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
                "stage_id": "evaluation-ordinary-bundle", "articles_stage_manifest_path": str(article_stage),
                "requirements_stage_manifest_paths": [str(requirements_stage)],
                "sampling_stage_manifest_path": str(sampling_dir / "stage-manifest.json"),
                "allow_controlled_test": True}), encoding="utf-8")
            result = self.invoke("render", "--request", str(request))

            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["code"], "evaluation_only_rejected")
            bundle_stage = manifest.parent / "workflow-stages" / "evaluation-ordinary-bundle"
            self.assertFalse(bundle_stage.exists(), "Evaluation-only content must not create an ordinary bundle stage.")

    def prepare_bundle_inputs(self, root: Path, suffix: str = "", field_value: str = "", summary_value: str = "A synthetic source obligation.",
                              source_inputs: tuple[Path,Path,Path,Path] | None = None,
                              source_mode: str = "ready", source_advance_path: Path | None = None,
                              applicability_value: str = "unknown", second_item: bool = False,
                              requirement_level_value: str = "mandatory", risk_tier_value: str = "engineering") -> tuple[Path, Path, Path, Path]:
        from tests.test_sampling_cli import SamplingCliTests
        sys.path.insert(0,str(ROOT/"scripts"))
        manifest, candidate, review, articles = source_inputs or SamplingCliTests().prepare_chinese_articles(root)
        source_advance = source_advance_path or manifest.parent / "source-stages" / "advance-sampling" / "stage-manifest.json"
        candidates = json.loads((candidate.parent / "candidates.json").read_text(encoding="utf-8"))
        block = candidates["blocks"][0]
        task_request = root / f"requirements-export{suffix}.json"
        task_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),
            "stage_id":f"req-export-audit{suffix}","source_advance_manifest_path":str(source_advance),
            "candidate_stage_manifest_path":str(candidate),"block_ids":[block["block_id"]],
            "task_id":f"req-task-audit{suffix or '-1'}","task_kind":"requirements","source_mode":source_mode,
            "expected_producer":{"model":"fixture-model","effort":"medium","role":"extractor"},
            "allow_controlled_test":True}),encoding="utf-8")
        exported=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"requirements_draft.py"),
            "export","--request",str(task_request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
        self.assertEqual(exported.returncode,0,exported.stdout+exported.stderr)
        task_stage=manifest.parent/"workflow-stages"/f"req-export-audit{suffix}"/"stage-manifest.json"
        task=json.loads((task_stage.parent/"task.json").read_text(encoding="utf-8"))
        span={"block_id":block["block_id"],"start":0,"end":1,"quote":block["original_text"][:1]}
        result_body={"requirements":[{"block_id":block["block_id"],"source_spans":[span],
            "summary":summary_value,"requirement_level":requirement_level_value,"applicability":applicability_value,
            "fields":[{"name":"limit","value":field_value,"source_spans":[span]}],"risk_tier":risk_tier_value,
            "rationale":"Applicability and engineering interpretation remain pending.","topic_id":"topic-audit",
            "test_item_ids":["item-audit"]}]}
        if second_item:
            second={**result_body["requirements"][0],"summary":"Independent second item obligation.",
                "fields":[{"name":"limit","value":"unchanged-second-item","source_spans":[span]}],
                "test_item_ids":["item-audit-2"]}
            result_body["requirements"].append(second)
        from job_contract import canonical_json
        digest=hashlib.sha256(canonical_json(result_body)).hexdigest()
        raw={"task_ref":"codex-agent:controlled-fixture","turn_or_call_id":"audit-fixture","model":"fixture-model",
            "effort":"medium","task_id":task["task_id"],"task_kind":"requirements",
            "request_sha256":task["request_sha256"],"result_content_sha256":digest,"evidence_kind":"test_only"}
        raw_path=root/f"requirements-raw{suffix}.json"; raw_path.write_bytes(canonical_json(raw))
        trace={"schema_version":"1.0","capture_method":"codex_subagent_tool",**raw,"captured_at":"2026-10-23T00:00:00Z",
            "raw_record":{"path":str(raw_path),"sha256":hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
        trace_path=root/f"requirements-trace{suffix}.json"; trace_path.write_bytes(canonical_json(trace))
        result={"schema_version":"1.0","task_id":task["task_id"],"task_kind":"requirements",
            "request_sha256":task["request_sha256"],"input_sha256":task["input_sha256"],
            "producer":{"execution_kind":"controlled_test","model":"fixture-model","effort":"medium","task_ref":raw["task_ref"]},
            "result":result_body,"evidence_refs":[{"kind":"codex_task_trace","path":str(trace_path),
                "sha256":hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}
        result_path=root/f"requirements-result{suffix}.json"; result_path.write_bytes(canonical_json(result))
        import_req=root/f"requirements-import{suffix}.json"
        import_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":f"req-import-audit{suffix}",
            "task_stage_manifest_path":str(task_stage),"result_path":str(result_path),"attempt_id":"audit-attempt",
            "allow_controlled_test":True}),encoding="utf-8")
        imported=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"requirements_draft.py"),
            "import","--request",str(import_req)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
        self.assertEqual(imported.returncode,0,imported.stdout+imported.stderr)
        requirement=manifest.parent/"workflow-stages"/f"req-import-audit{suffix}"/"stage-manifest.json"
        sample_req=root/f"sampling-request{suffix}.json"
        sample_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":f"sample-audit{suffix}",
            "stage_kind":"source","seed":"audit-seed","candidate_stage_manifest_path":str(candidate),
            "source_review_stage_manifest_path":str(review),"requirements_stage_manifest_paths":[str(requirement)],
            "allow_controlled_test":True}),encoding="utf-8")
        sampled=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"sampling.py"),"plan",
            "--request",str(sample_req)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
        self.assertEqual(sampled.returncode,0,sampled.stdout+sampled.stderr)
        sampling=manifest.parent/"workflow-stages"/f"sample-audit{suffix}"/"stage-manifest.json"
        return manifest,articles,requirement,sampling

    def add_controlled_translation(self, root: Path, manifest: Path, articles: Path) -> Path:
        article_record=json.loads(articles.read_text(encoding="utf-8"))
        inputs={item["role"]:Path(item["path"]) for item in article_record["inputs"]}
        candidate=inputs["candidate_stage_manifest"]
        advance=inputs["source_advance_manifest"]
        candidate_data=json.loads((candidate.parent/"candidates.json").read_text(encoding="utf-8"))
        block=candidate_data["blocks"][0]
        from tests.workflow_fixtures import import_controlled_translation
        translation=import_controlled_translation(root,manifest,candidate,advance,block,block["original_text"],suffix="bundle-provenance")
        ready=json.loads((advance.parent/"draft-input.json").read_text(encoding="utf-8"))["ready_for_draft"]
        request=root/"translated-articles-request.json"
        request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),
            "stage_id":"articles-bundle-provenance","candidate_stage_manifest_path":str(candidate),
            "source_advance_manifest_path":str(advance),"translation_stage_manifest_paths":[str(translation)],
            "expected_block_ids":ready,"allow_controlled_test":True}),encoding="utf-8")
        built=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"draft_articles.py"),
            "build","--request",str(request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
        self.assertEqual(built.returncode,0,built.stdout+built.stderr)
        return manifest.parent/"workflow-stages"/"articles-bundle-provenance"/"stage-manifest.json"

    def test_typed_dependencies_render_source_bound_draft_bundle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="esa-audit-bundle-") as temporary:
            root=Path(temporary)
            manifest,articles,requirements,sampling=self.prepare_bundle_inputs(root,second_item=True)
            articles=self.add_controlled_translation(root,manifest,articles)
            request=root/"bundle-request.json"
            payload={"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"bundle-audit",
                "articles_stage_manifest_path":str(articles),"requirements_stage_manifest_paths":[str(requirements)],
                "sampling_stage_manifest_path":str(sampling),"allow_controlled_test":True}
            request.write_text(json.dumps(payload),encoding="utf-8")
            result=self.invoke("render","--request",str(request))
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            stage=manifest.parent/"workflow-stages"/"bundle-audit"
            bundle=json.loads((stage/"bundle-manifest.json").read_text(encoding="utf-8"))
            identity=json.loads((stage/"identity-map.json").read_text(encoding="utf-8"))
            self.assertEqual(bundle["status"],"draft_pending_review")
            self.assertTrue(bundle["test_only"])
            self.assertEqual(bundle["execution_kind"],"controlled_test")
            self.assertIn("test_only",bundle["provenance"]["evidence_kind"])
            self.assertEqual(bundle["provenance"]["source_execution_kind"],["actual_local"])
            self.assertEqual(bundle["provenance"]["model_execution_kind"],["controlled_test"])
            self.assertFalse(bundle["professional_approval"])
            self.assertEqual(bundle["packages"][0]["review_status"],"pending")
            item=bundle["packages"][0]["items"][0]
            self.assertEqual(item["item_id"],"item-audit")
            second_item=next(entry for entry in bundle["packages"][0]["items"] if entry["item_id"]=="item-audit-2")
            from job_contract import canonical_json
            self.assertEqual(hashlib.sha256(canonical_json(item["content"])).hexdigest(),item["content_sha256"])
            self.assertEqual(item["content"]["source_identity"]["source_sha256"],bundle["source_sha256"])
            self.assertIn("source_spans",item["content"]["requirements"][0])
            imported_stage=json.loads(requirements.read_text(encoding="utf-8"))
            task_manifest=Path(next(entry["path"] for entry in imported_stage["inputs"] if entry["role"]=="task_stage_manifest"))
            task=json.loads((task_manifest.parent/"task.json").read_text(encoding="utf-8"))
            block=task["blocks"][0]
            source_projection=next(source for source in item["content"]["source_blocks"] if source["block_id"]==block["block_id"])
            self.assertEqual(source_projection["source_content_sha256"],hashlib.sha256(block["original_text"].encode("utf-8")).hexdigest())
            self.assertEqual(source_projection["source_mode"],"ready")
            self.assertEqual(identity["packages"][0]["items"],bundle["packages"][0]["items"])
            self.assertFalse(any(exception["type"]=="semantic_not_executed"
                for exception in bundle["packages"][0]["exceptions"]))
            self.assertEqual(bundle["packages"][0]["semantic_status"],"not_applicable_source_only")
            self.assertEqual(bundle["optional_checks"]["semantic"],"not_applicable_source_only")
            self.assertTrue(any(exception["type"]=="reference_not_executed" and exception["status"]=="not_executed"
                for exception in bundle["packages"][0]["exceptions"]))
            self.assertTrue(any(exception["type"]=="applicability_unknown" and exception["status"]=="open"
                for exception in bundle["packages"][0]["exceptions"]))
            self.assertTrue(bundle["quality_epoch"])
            self.assertEqual(bundle["packages"][0]["quality_epoch"],bundle["quality_epoch"])
            self.assertEqual(bundle["packages"][0]["execution_kind"],"controlled_test")
            self.assertIn("test_only",bundle["packages"][0]["evidence_kind"])
            article_record=json.loads(articles.read_text(encoding="utf-8"))
            source_inputs={item["role"]:Path(item["path"]) for item in article_record["inputs"]}
            candidate_doc=json.loads((source_inputs["candidate_stage_manifest"].parent/"candidates.json").read_text(encoding="utf-8"))
            pending_block=candidate_doc["blocks"][0]
            from tests.test_source_review_cli import SourceReviewCliTests
            from tests.test_source_advance_cli import SourceAdvanceCliTests
            review_fixture=SourceReviewCliTests()
            pending_review_inventory=review_fixture.make_inventory(candidate_doc["source"]["sha256"],candidate_doc,
                omit_annex=True,explicit_empty=True)
            pending_risk_map={"schema_version":"1.0","source_sha256":candidate_doc["source"]["sha256"],
                "blocks":[{"block_id":block["block_id"],
                    "risk_tier":"safety_critical" if block["block_id"]==pending_block["block_id"] else "ordinary",
                    "rationale":"Candidate engineering requirement requires professional review." if block["block_id"]==pending_block["block_id"] else "Routine source scope."}
                    for block in candidate_doc["blocks"]]}
            pending_review_root=root/"pending-review"
            pending_review_root.mkdir()
            _,pending_review_dir=review_fixture.run_review(pending_review_root,"review-with-pending-page",manifest,
                source_inputs["candidate_stage_manifest"],candidate_doc,expected=pending_review_inventory,risk_map=pending_risk_map)
            pending_advance_helper=SourceAdvanceCliTests()
            pending_advance_dir,pending_advance_result=pending_advance_helper.advance(root,manifest,
                source_inputs["candidate_stage_manifest"],pending_review_dir/"stage-manifest.json",
                stage_id="advance-with-pending-page",allow_controlled_test=True)
            pending_advance_manifest=pending_advance_dir/"stage-manifest.json"
            ready_ids=pending_advance_result["ready_for_draft"]
            self.assertTrue(ready_ids)
            self.assertNotIn(pending_block["block_id"],ready_ids)
            pending_manifest,pending_articles_unused,pending_requirements,pending_sampling=self.prepare_bundle_inputs(root,"-pending",
                source_inputs=(manifest,source_inputs["candidate_stage_manifest"],
                    pending_review_dir/"stage-manifest.json",articles),source_mode="pending_review",
                source_advance_path=pending_advance_manifest)
            self.assertTrue(ready_ids)
            article_request=root/"articles-excluding-pending.json"
            article_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(pending_manifest),
                "stage_id":"articles-excluding-pending","candidate_stage_manifest_path":str(source_inputs["candidate_stage_manifest"]),
                "source_advance_manifest_path":str(pending_advance_manifest),
                "translation_stage_manifest_paths":[],"expected_block_ids":ready_ids,"allow_controlled_test":True}),encoding="utf-8")
            article_build=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"draft_articles.py"),
                "build","--request",str(article_request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
            self.assertEqual(article_build.returncode,0,article_build.stdout+article_build.stderr)
            pending_article_stage=pending_manifest.parent/"workflow-stages"/"articles-excluding-pending"/"stage-manifest.json"
            pending_bundle_request=root/"bundle-request-pending-source.json"
            pending_bundle_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(pending_manifest),
                "stage_id":"bundle-pending-source","articles_stage_manifest_path":str(pending_article_stage),
                "requirements_stage_manifest_paths":[str(pending_requirements)],
                "sampling_stage_manifest_path":str(pending_sampling),"allow_controlled_test":True}),encoding="utf-8")
            pending_render=self.invoke("render","--request",str(pending_bundle_request))
            self.assertEqual(pending_render.returncode,0,pending_render.stdout+pending_render.stderr)
            pending_stage=pending_manifest.parent/"workflow-stages"/"bundle-pending-source"
            pending_bundle=json.loads((pending_stage/"bundle-manifest.json").read_text(encoding="utf-8"))
            pending_requirement=json.loads((pending_requirements.parent/"requirements.json").read_text(encoding="utf-8"))["requirements"][0]
            pending_note=next((pending_stage/"staging"/"packages").rglob("*.md")).read_text(encoding="utf-8")
            self.assertEqual(pending_requirement["source_status"],"source_pending_review")
            self.assertIn("source_pending_review",pending_note)
            self.assertIn(f"page {pending_block['source']['pdf_page']}",pending_note)
            self.assertIn(pending_block["block_id"],pending_note)
            self.assertIn(pending_requirement["requirement_id"],pending_bundle["packages"][0]["unresolved_requirements"])
            pending_source_exception=next(exception for exception in pending_bundle["packages"][0]["exceptions"]
                if exception["type"]=="source_pending_review")
            self.assertIn(pending_requirement["requirement_id"],pending_source_exception["affected_requirement_ids"])
            self.assertEqual(pending_source_exception["details"]["required_review_category"],"source_review")
            self.assertEqual(pending_source_exception["details"]["source_locators"][0]["block_id"],pending_block["block_id"])
            self.assertEqual(pending_source_exception["details"]["source_locators"][0]["source_metadata"],pending_block["source"])
            pending_item=pending_bundle["packages"][0]["items"][0]
            self.assertEqual(pending_item["content"]["source_blocks"][0]["source_mode"],"pending_review")
            self.assertFalse(pending_bundle["professional_approval"])
            self.assertEqual(identity["packages"][0]["stable_id"],bundle["packages"][0]["stable_id"])
            note=next((stage/"staging"/"packages").rglob("*.md")).read_text(encoding="utf-8")
            self.assertIn("Draft for professional review",note)
            self.assertIn("Source: [page 1](../../source-index.md#page-1)",note)
            self.assertTrue((stage/"staging"/"source-index.md").is_file())
            self.assertTrue((stage/"staging"/"packages.base").is_file())
            sys.path.insert(0,str(ROOT/"scripts"))
            from audit_bundle import load_bundle_stage
            from workflow_contract import WorkflowError
            loaded=load_bundle_stage(stage/"stage-manifest.json",allow_controlled_test=True)
            self.assertEqual(loaded["bundle"],bundle)
            self.assertEqual(loaded["packages"][0]["items"],bundle["packages"][0]["items"])
            self.assertEqual(loaded["packages"][0]["exceptions"],bundle["packages"][0]["exceptions"])
            self.assertTrue(loaded["test_only"])
            repeat_request=root/"bundle-request-repeat.json"
            repeat_request.write_text(json.dumps({**payload,"stage_id":"bundle-audit-repeat"}),encoding="utf-8")
            repeated_stage_result=self.invoke("render","--request",str(repeat_request))
            self.assertEqual(repeated_stage_result.returncode,0,repeated_stage_result.stdout+repeated_stage_result.stderr)
            repeated_bundle=json.loads((manifest.parent/"workflow-stages"/"bundle-audit-repeat"/"bundle-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(repeated_bundle["packages"][0]["package_version"],bundle["packages"][0]["package_version"])
            self.assertEqual(repeated_bundle["packages"][0]["items"][0]["content_sha256"],item["content_sha256"])
            from workflow_contract import build_workflow_stage_record, commit_workflow_stage, resolve_workflow_stage_directory, validate_workflow_job
            old_outputs={name:path.read_bytes() for name,path in loaded["files"].items()}
            old_manifest=json.loads(old_outputs["bundle-manifest.json"])
            old_manifest["quality_epoch"]="0"*64
            old_outputs["bundle-manifest.json"]=canonical_json(old_manifest)
            old_identity=json.loads(old_outputs["identity-map.json"])
            old_identity["quality_epoch"]="0"*64
            old_outputs["identity-map.json"]=canonical_json(old_identity)
            old_request=json.loads(old_outputs["bundle-request.json"])
            old_request["stage_id"]="bundle-audit-old-epoch"
            old_outputs["bundle-request.json"]=canonical_json(old_request)
            old_job=validate_workflow_job(manifest)
            old_record=build_workflow_stage_record(job=old_job,stage_id=old_request["stage_id"],stage_type="audit_bundle",
                request=old_request,inputs=loaded["stage"]["manifest"]["inputs"],outputs=[{"path":name,
                    "sha256":hashlib.sha256(data).hexdigest()} for name,data in sorted(old_outputs.items())])
            old_stage_dir=resolve_workflow_stage_directory(old_job,old_request["stage_id"])
            commit_workflow_stage(stage_dir=old_stage_dir,record=old_record,output_bytes=old_outputs)
            old_stage=old_stage_dir
            with self.assertRaises(WorkflowError) as old_epoch:
                load_bundle_stage(old_stage/"stage-manifest.json",allow_controlled_test=True)
            self.assertEqual(old_epoch.exception.code,"bundle_quality_epoch_mismatch")
            from audit_bundle import _make_packages
            from draft_articles import load_articles_stage
            from requirements_draft import load_requirements_stage
            from sampling import load_sampling_stage
            from workflow_contract import validate_workflow_job
            from quality_control import assert_quality_consumable
            article_data=load_articles_stage(articles,allow_controlled_test=True)
            requirement_data=load_requirements_stage(requirements,allow_controlled_test=True)
            sampling_data=load_sampling_stage(sampling,allow_controlled_test=True)
            finding_card={"card_id":"semantic-open-card","block_id":requirement_data["requirements"]["requirements"][0]["block_id"],
                "category":"obligation","rationale":"A checked semantic finding remains for professional review."}
            semantic={"input_kind":"synthetic","execution_kind":"controlled_test","test_only":True,
                "evidence_kind":"test_only","affected_package_ids":["topic-audit"],"_check_kind":"semantic",
                "_cards":[finding_card,{"category":"unlocated global card"}],
                "_unresolved_block_ids":[requirement_data["requirements"]["requirements"][0]["block_id"]]}
            semantic_report,_,_=_make_packages(validate_workflow_job(manifest),article_data,[requirement_data],
                sampling_data,[semantic],[hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in (articles,requirements,sampling)],
                quality_epoch=assert_quality_consumable(manifest,stage_kind="staging"))
            self.assertEqual(semantic_report["packages"][0]["semantic_status"],"open")
            self.assertTrue(semantic_report["packages"][0]["open_card_ids"])
            self.assertTrue(any(exception["type"]=="semantic_card" and exception["status"]=="open"
                for exception in semantic_report["packages"][0]["exceptions"]))
            self.assertTrue(any(exception["type"]=="semantic_unresolved" and exception["status"]=="open"
                for exception in semantic_report["packages"][0]["exceptions"]))
            unlocated=next(exception for exception in semantic_report["packages"][0]["exceptions"]
                if exception["type"]=="semantic_card" and exception["details"]["card"].get("category")=="unlocated global card")
            self.assertEqual(unlocated["affected_item_ids"],semantic_report["packages"][0]["item_ids"])
            with self.assertRaises(WorkflowError) as denied:
                load_bundle_stage(stage/"stage-manifest.json")
            self.assertEqual(denied.exception.code,"controlled_test_forbidden")
            self.assertEqual(bundle["optional_checks"],{"semantic":"not_applicable_source_only","reference":"not_executed"})
            req_doc=json.loads((requirements.parent/"requirements.json").read_text(encoding="utf-8"))
            row=req_doc["requirements"][0]
            span=row["source_spans"][0]
            catalog=root/"reference-catalog.json"
            catalog.write_text(json.dumps({"schema_version":"1.0","references":[{"reference_id":"ref-pending-edition",
                "requirement_id":row["requirement_id"],"standard_id":"ISO 1234","edition":None,"clause":"4.2",
                "citation_span":span,"identity_kind":"user_provided","file_path":None,"file_sha256":None,
                "file_standard_id":None,"file_edition":None}]}),encoding="utf-8")
            reference_request=root/"reference-request.json"
            reference_request.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),
                "stage_id":"reference-audit-bundle","source_review_stage_manifest_path":str(manifest.parent/"source-stages"/"review-sampling"/"stage-manifest.json"),
                "requirements_stage_manifest_path":str(requirements),"reference_catalog_path":str(catalog),"allow_controlled_test":True}),encoding="utf-8")
            checked=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"reference_check.py"),
                "check","--request",str(reference_request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
            self.assertEqual(checked.returncode,0,checked.stdout+checked.stderr)
            reference_stage=manifest.parent/"workflow-stages"/"reference-audit-bundle"/"stage-manifest.json"
            reference_bundle_request=root/"bundle-request-reference.json"
            reference_bundle_request.write_text(json.dumps({**payload,"stage_id":"bundle-audit-reference",
                "reference_stage_manifest_paths":[str(reference_stage)]}),encoding="utf-8")
            included=self.invoke("render","--request",str(reference_bundle_request))
            self.assertEqual(included.returncode,0,included.stdout+included.stderr)
            with_cards=json.loads((manifest.parent/"workflow-stages"/"bundle-audit-reference"/"bundle-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(with_cards["packages"][0]["reference_status"],"open",json.dumps(with_cards,ensure_ascii=False))
            self.assertEqual(with_cards["optional_checks"]["reference"],"pending_review")
            self.assertTrue(any(card["kind"]=="reference" for card in with_cards["cards"]))
            self.assertTrue(any(exception["type"]=="reference_card" for exception in with_cards["packages"][0]["exceptions"]))
            repeated=self.invoke("render","--request",str(request))
            self.assertEqual(json.loads(repeated.stdout)["code"],"idempotent")
            manifest2,articles2,requirements2,sampling2=self.prepare_bundle_inputs(root,"-changed","new field content",second_item=True,
                source_inputs=(manifest,manifest.parent/"source-stages"/"text-sampling"/"stage-manifest.json",
                 manifest.parent/"source-stages"/"review-sampling"/"stage-manifest.json",articles))
            request2=root/"bundle-request-changed.json"
            request2.write_text(json.dumps({**payload,"stage_id":"bundle-audit-changed",
                "articles_stage_manifest_path":str(articles2),"requirements_stage_manifest_paths":[str(requirements2)],
                "sampling_stage_manifest_path":str(sampling2)}),encoding="utf-8")
            changed=self.invoke("render","--request",str(request2))
            self.assertEqual(changed.returncode,0,changed.stdout+changed.stderr)
            changed_bundle=json.loads((manifest2.parent/"workflow-stages"/"bundle-audit-changed"/"bundle-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(changed_bundle["packages"][0]["stable_id"],bundle["packages"][0]["stable_id"])
            self.assertNotEqual(changed_bundle["packages"][0]["package_version"],bundle["packages"][0]["package_version"])
            self.assertNotEqual(changed_bundle["packages"][0]["items"][0]["content_sha256"],item["content_sha256"])
            changed_second=next(entry for entry in changed_bundle["packages"][0]["items"] if entry["item_id"]=="item-audit-2")
            self.assertEqual(changed_second["content_sha256"],second_item["content_sha256"],
                "an unrelated item must retain its content hash when the first item changes")
            self.assertTrue((stage/"staging"/"packages"/bundle["packages"][0]["stable_id"]/
                f"{bundle['packages'][0]['package_version']}.md").is_file(),"a newer package version must preserve the earlier version")
            staged_note=next((stage/"staging"/"packages").rglob("*.md"))
            staged_note.write_text(staged_note.read_text(encoding="utf-8")+"\nTampered after commit.\n",encoding="utf-8")
            with self.assertRaises(WorkflowError) as tampered:
                load_bundle_stage(stage/"stage-manifest.json",allow_controlled_test=True)
            self.assertEqual(tampered.exception.code,"stage_conflict")
            duplicate_request=root/"bundle-request-duplicates.json"
            duplicate_request.write_text(json.dumps({**payload,"stage_id":"bundle-audit-duplicates",
                "requirements_stage_manifest_paths":[str(requirements),str(requirements2)],
                "sampling_stage_manifest_path":str(sampling2)}),encoding="utf-8")
            duplicate=self.invoke("render","--request",str(duplicate_request))
            self.assertEqual(duplicate.returncode,0,duplicate.stdout+duplicate.stderr)
            duplicate_stage=manifest.parent/"workflow-stages"/"bundle-audit-duplicates"
            duplicate_map=json.loads((duplicate_stage/"identity-map.json").read_text(encoding="utf-8"))
            self.assertEqual(duplicate_map["conflicts"][0]["reason"],"same_identity_different_content")
            self.assertEqual(duplicate_map["packages"],[])
            self.assertIn("Identity conflict",(duplicate_stage/"staging"/"conflicts.md").read_text(encoding="utf-8"))
            manifest3,articles3,requirements3,sampling3=self.prepare_bundle_inputs(root,"-reinterpreted","changed field and summary",
                "A materially changed interpretation of the same test item.",
                source_inputs=(manifest,manifest.parent/"source-stages"/"text-sampling"/"stage-manifest.json",
                    manifest.parent/"source-stages"/"review-sampling"/"stage-manifest.json",articles),
                applicability_value="applicable",second_item=True)
            reinterpreted_request=root/"bundle-request-reinterpreted.json"
            reinterpreted_request.write_text(json.dumps({**payload,"stage_id":"bundle-audit-reinterpreted",
                "articles_stage_manifest_path":str(articles3),"requirements_stage_manifest_paths":[str(requirements3)],
                "sampling_stage_manifest_path":str(sampling3)}),encoding="utf-8")
            reinterpreted=self.invoke("render","--request",str(reinterpreted_request))
            self.assertEqual(reinterpreted.returncode,0,reinterpreted.stdout+reinterpreted.stderr)
            reinterpreted_bundle=json.loads((manifest3.parent/"workflow-stages"/"bundle-audit-reinterpreted"/"bundle-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(reinterpreted_bundle["packages"][0]["stable_id"],bundle["packages"][0]["stable_id"])
            self.assertNotEqual(reinterpreted_bundle["packages"][0]["package_version"],bundle["packages"][0]["package_version"])
            ambiguous_request=root/"bundle-request-ambiguous-item.json"
            ambiguous_request.write_text(json.dumps({**payload,"stage_id":"bundle-audit-ambiguous-item",
                "requirements_stage_manifest_paths":[str(requirements),str(requirements3)],
                "sampling_stage_manifest_path":str(sampling3)}),encoding="utf-8")
            ambiguous=self.invoke("render","--request",str(ambiguous_request))
            self.assertEqual(ambiguous.returncode,0,ambiguous.stdout+ambiguous.stderr)
            ambiguous_map=json.loads((manifest.parent/"workflow-stages"/"bundle-audit-ambiguous-item"/"identity-map.json").read_text(encoding="utf-8"))
            self.assertIn("test_item_id_ambiguous_requirement",{conflict["reason"] for conflict in ambiguous_map["conflicts"]})
            self.assertEqual(ambiguous_map["packages"],[])
            self.assertTrue(any(exception["type"]=="identity_conflict" and exception["status"]=="conflict"
                for exception in ambiguous_map["exceptions"]))
            foreign_root=root/"foreign-job"
            foreign_root.mkdir()
            from tests.test_sampling_cli import SamplingCliTests
            foreign_manifest,_,_=SamplingCliTests().prepare_reviewed_source(foreign_root,1,source_lang="zh")
            from workflow_contract import workflow_stage_sha256
            from job_contract import canonical_json
            binding_stage=manifest.parent/"workflow-stages"/"bundle-audit-reference"
            saved_request_path=binding_stage/"bundle-request.json"
            saved_request=json.loads(saved_request_path.read_text(encoding="utf-8"))
            foreign_request={**saved_request,"manifest_path":str(foreign_manifest)}
            saved_request_path.write_bytes(canonical_json(foreign_request))
            stage_record=json.loads((binding_stage/"stage-manifest.json").read_text(encoding="utf-8"))
            next(output for output in stage_record["outputs"] if output["path"]=="bundle-request.json")["sha256"]=hashlib.sha256(saved_request_path.read_bytes()).hexdigest()
            stage_record["request_sha256"]=hashlib.sha256(canonical_json(foreign_request)).hexdigest()
            stage_record["manifest_sha256"]=workflow_stage_sha256(stage_record)
            (binding_stage/"stage-manifest.json").write_bytes(canonical_json(stage_record))
            with self.assertRaises(WorkflowError) as foreign:
                load_bundle_stage(binding_stage/"stage-manifest.json",allow_controlled_test=True)
            self.assertEqual(foreign.exception.code,"bundle_request_job_mismatch")
            changed_stage=manifest.parent/"workflow-stages"/"bundle-audit-changed"
            changed_request_path=changed_stage/"bundle-request.json"
            changed_request=json.loads(changed_request_path.read_text(encoding="utf-8"))
            changed_request["requirements_stage_manifest_paths"]=[str(requirements)]
            changed_request_path.write_bytes(canonical_json(changed_request))
            changed_record=json.loads((changed_stage/"stage-manifest.json").read_text(encoding="utf-8"))
            next(output for output in changed_record["outputs"] if output["path"]=="bundle-request.json")["sha256"]=hashlib.sha256(changed_request_path.read_bytes()).hexdigest()
            changed_record["request_sha256"]=hashlib.sha256(canonical_json(changed_request)).hexdigest()
            changed_record["manifest_sha256"]=workflow_stage_sha256(changed_record)
            (changed_stage/"stage-manifest.json").write_bytes(canonical_json(changed_record))
            with self.assertRaises(WorkflowError) as inputs_mismatch:
                load_bundle_stage(changed_stage/"stage-manifest.json",allow_controlled_test=True)
            self.assertEqual(inputs_mismatch.exception.code,"bundle_request_inputs_mismatch")
            candidate_manifest=Path(next(item["path"] for item in json.loads(articles.read_text(encoding="utf-8"))["inputs"]
                if item["role"]=="candidate_stage_manifest"))
            candidate_doc=json.loads(candidate_manifest.read_text(encoding="utf-8"))
            sample_plan=json.loads((sampling.parent/"sampling-plan.json").read_text(encoding="utf-8"))
            control_evidence=root/"quality-control-evidence.txt"
            control_evidence.write_text("synthetic sampled number discrepancy",encoding="utf-8")
            control_payload={"schema_version":"1.0","manifest_path":str(manifest),"event_id":"audit-bundle-pause",
                "stage_kind":"source","phase_revision":candidate_doc["manifest_sha256"],
                "population_sha256":sample_plan["population_sha256"],
                "sampling_plan_sha256":hashlib.sha256((sampling.parent/"sampling-plan.json").read_bytes()).hexdigest(),
                "sampling_stage_manifest_path":str(sampling),"target_stage_manifest_path":str(candidate_manifest),
                "item_id":sample_plan["union_ids"][0],"defect_type":"number",
                "evidence":{"path":str(control_evidence),"sha256":hashlib.sha256(control_evidence.read_bytes()).hexdigest()},
                "actor":"controlled-test","occurred_at":"2026-10-23T00:00:00Z","evidence_kind":"test_only"}
            control_request=root/"quality-control-request.json"
            control_request.write_text(json.dumps(control_payload),encoding="utf-8")
            recorded=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"quality_control.py"),
                "record","--request",str(control_request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
            self.assertEqual(recorded.returncode,0,recorded.stdout+recorded.stderr)
            control_render=root/"bundle-request-paused.json"
            control_render.write_text(json.dumps({**payload,"stage_id":"bundle-paused"}),encoding="utf-8")
            control_result=self.invoke("render","--request",str(control_render))
            self.assertEqual(control_result.returncode,2,control_result.stdout+control_result.stderr)
            self.assertEqual(json.loads(control_result.stdout)["code"],"quality_paused")
            blocked_stage=manifest.parent/"workflow-stages"/"bundle-paused"
            diagnostic=json.loads((blocked_stage/"diagnostic-report.json").read_text(encoding="utf-8"))
            self.assertEqual(diagnostic["rendered_body_files"],[])
            self.assertFalse((blocked_stage/"bundle-manifest.json").exists())
            self.assertFalse((blocked_stage/"staging").exists())
            with self.assertRaises(WorkflowError) as paused_consumer:
                load_bundle_stage(stage/"stage-manifest.json",allow_controlled_test=True)
            self.assertEqual(paused_consumer.exception.code,"quality_paused")


if __name__ == "__main__":
    unittest.main()
