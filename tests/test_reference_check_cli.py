"""Public CLI behavior for reference availability checks."""
from __future__ import annotations
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
import hashlib

ROOT=Path(__file__).resolve().parents[1]
CLI=ROOT/"scripts"/"reference_check.py"

class ReferenceCheckCliTests(unittest.TestCase):
    def invoke(self,args:list[str],expected:int)->subprocess.CompletedProcess[str]:
        env=os.environ.copy(); env["PYTHONPATH"]=os.pathsep.join([str(ROOT/"scripts"),env.get("PYTHONPATH","")])
        p=subprocess.run([sys.executable,"-X","utf8",str(CLI),*args],cwd=ROOT,capture_output=True,text=True,encoding="utf-8",env=env)
        evidence=os.environ.get("ESA_TEST_EVIDENCE_DIR")
        if evidence:
            with (Path(evidence)/"cli-observations.log").open("a",encoding="utf-8") as f: f.write(f"COMMAND: python -X utf8 scripts/reference_check.py {' '.join(args)}\nEXIT: {p.returncode}\nSTDOUT:\n{p.stdout}STDERR:\n{p.stderr}\n")
        self.assertEqual(p.returncode,expected,p.stdout+p.stderr); return p

    def test_cli_exposes_check_and_typed_loader_contract(self)->None:
        p=self.invoke(["--help"],0)
        self.assertIn("check",p.stdout)

    def test_nonexistent_request_is_rejected_as_json(self)->None:
        p=self.invoke(["check","--request",str(ROOT/"absent-reference-request.json")],3)
        self.assertEqual(json.loads(p.stdout)["status"],"rejected")

    def test_unknown_edition_becomes_open_card_bound_to_requirement_and_package(self)->None:
        from tests.test_source_advance_cli import SourceAdvanceCliTests
        sys.path.insert(0,str(ROOT/"scripts"))
        import job_contract
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary); source_fixture=SourceAdvanceCliTests()
            manifest,candidate_manifest,review_manifest,candidate=source_fixture.prepare_pipeline(root)
            advance_stage,_=source_fixture.advance(root,manifest,candidate_manifest,review_manifest)
            from tests.test_source_review_cli import SourceReviewCliTests
            review_fixture=SourceReviewCliTests(); expected=review_fixture.make_inventory(candidate["source"]["sha256"],candidate)
            block=candidate["blocks"][0]; inventory_id="I-"+hashlib.sha256(b"reference-inventory-item").hexdigest()[:20]; expected["domains"]["references"]={"status":"candidate","items":[{"item_id":inventory_id,"kind":"references","label":"Uncataloged reference","source":{"sha256":candidate["source"]["sha256"],"pdf_page":1,"block_ids":[block["block_id"]]},"status":"candidate","evidence_refs":["reference:1"]}]}
            review_root=root/"reference-inventory"; review_root.mkdir()
            _,review_dir=review_fixture.run_review(review_root,"reference-inventory-review",manifest,candidate_manifest,candidate,expected=expected)
            review_manifest=review_dir/"stage-manifest.json"
            task_id="reference-requirements-task"
            export={"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"requirements-export","source_advance_manifest_path":str(advance_stage/"stage-manifest.json"),"candidate_stage_manifest_path":str(candidate_manifest),"block_ids":[block["block_id"]],"task_id":task_id,"task_kind":"requirements","source_mode":"ready","expected_producer":{"model":"gpt-6.1-sol","effort":"high","role":"extractor"},"allow_controlled_test":True}
            export_path=root/"requirements-export.json"; export_path.write_text(json.dumps(export),encoding="utf-8")
            env=os.environ.copy(); env["PYTHONPATH"]=os.pathsep.join([str(ROOT/"scripts"),env.get("PYTHONPATH","")])
            def run(script:Path,args:list[str])->subprocess.CompletedProcess[str]:
                p=subprocess.run([sys.executable,"-X","utf8",str(script),*args],cwd=ROOT,capture_output=True,text=True,encoding="utf-8",env=env)
                self.assertEqual(p.returncode,0,p.stdout+p.stderr); return p
            run(ROOT/"scripts"/"requirements_draft.py",["export","--request",str(export_path)])
            task_dir=manifest.parent/"workflow-stages"/"requirements-export"; task=json.loads((task_dir/"task.json").read_text(encoding="utf-8"))
            text=block["original_text"]; quote=text
            full_span={"block_id":block["block_id"],"start":0,"end":len(text),"quote":quote}
            extracted={"requirements":[{"block_id":block["block_id"],"source_spans":[full_span],"summary":"Potential standard reference","requirement_level":"mandatory","applicability":"applicable","fields":[{"name":"citation","source_spans":[full_span]}],"conditions":[],"exceptions":[],"risk_tier":"unknown","rationale":"Requires review","topic_id":"topic-reference","test_item_ids":["item-reference"]}]}
            digest=hashlib.sha256(job_contract.canonical_json(extracted)).hexdigest()
            raw={"task_ref":"codex-agent:fixture","turn_or_call_id":"reference-fixture","model":"gpt-6.1-sol","effort":"high","task_id":task_id,"task_kind":"requirements","request_sha256":task["request_sha256"],"result_content_sha256":digest,"evidence_kind":"test_only"}
            raw_path=root/"raw.json"; raw_path.write_bytes(job_contract.canonical_json(raw)); trace={"schema_version":"1.0","capture_method":"codex_subagent_tool",**raw,"captured_at":"2026-10-23T00:00:00Z","raw_record":{"path":str(raw_path),"sha256":hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
            trace_path=root/"trace.json"; trace_path.write_bytes(job_contract.canonical_json(trace))
            result={"schema_version":"1.0","task_id":task_id,"task_kind":"requirements","request_sha256":task["request_sha256"],"input_sha256":task["input_sha256"],"producer":{"execution_kind":"controlled_test","model":"gpt-6.1-sol","effort":"high","task_ref":raw["task_ref"]},"result":extracted,"evidence_refs":[{"kind":"codex_task_trace","path":str(trace_path),"sha256":hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}
            result_path=root/"result.json"; result_path.write_bytes(job_contract.canonical_json(result))
            import_path=root/"requirements-import.json"; import_path.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"requirements-import","task_stage_manifest_path":str(task_dir/"stage-manifest.json"),"result_path":str(result_path),"attempt_id":"reference-attempt","allow_controlled_test":True}),encoding="utf-8")
            run(ROOT/"scripts"/"requirements_draft.py",["import","--request",str(import_path)])
            req_stage=manifest.parent/"workflow-stages"/"requirements-import"/"stage-manifest.json"
            row=json.loads((req_stage.parent/"requirements.json").read_text(encoding="utf-8"))["requirements"][0]
            catalog={"schema_version":"1.0","references":[{"reference_id":"ref-unknown-edition","requirement_id":row["requirement_id"],"standard_id":"ISO 1234","edition":None,"clause":"4.2","citation_span":row["source_spans"][0],"identity_kind":"user_provided","file_path":None,"file_sha256":None,"file_standard_id":None,"file_edition":None}]}
            catalog_path=root/"catalog.json"; catalog_path.write_text(json.dumps(catalog),encoding="utf-8")
            request={"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"reference-check","source_review_stage_manifest_path":str(review_manifest),"requirements_stage_manifest_path":str(req_stage),"reference_catalog_path":str(catalog_path),"allow_controlled_test":True}
            request_path=root/"reference-request.json"; request_path.write_text(json.dumps(request),encoding="utf-8")
            completed=self.invoke(["check","--request",str(request_path)],0); self.assertEqual(json.loads(completed.stdout)["status"],"complete")
            stage=manifest.parent/"workflow-stages"/"reference-check"; report=json.loads((stage/"reference-report.json").read_text(encoding="utf-8")); cards=json.loads((stage/"cards.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"],"unresolved"); self.assertEqual(report["references"][0]["availability"],"not_assessable")
            self.assertEqual((report["input_kind"],report["execution_kind"],report["test_only"],report["evidence_kind"]),("synthetic","controlled_test",True,"test_only"))
            self.assertEqual(report["history_comparison"]["status"],"not_provided")
            self.assertEqual(cards["cards"][0]["affected_requirement_ids"],[row["requirement_id"]]); self.assertEqual(cards["cards"][0]["affected_package_ids"],["topic-reference"])
            missing_entry=next(card for card in cards["cards"] if card["reason"]=="reference_catalog_entry_missing")
            self.assertEqual(missing_entry["reference_id"],inventory_id); self.assertEqual(missing_entry["affected_requirement_ids"],[row["requirement_id"]]); self.assertTrue(missing_entry["related_source_review_card_ids"])
            self.assertEqual((cards["cards"][0]["input_kind"],cards["cards"][0]["execution_kind"],cards["cards"][0]["test_only"],cards["cards"][0]["evidence_kind"]),("synthetic","controlled_test",True,"test_only"))
            sys.path.insert(0,str(ROOT/"scripts")); from reference_check import load_reference_stage; from workflow_contract import WorkflowError
            with self.assertRaises(WorkflowError) as denied: load_reference_stage(stage/"stage-manifest.json")
            self.assertEqual(denied.exception.code,"test_only_evidence_forbidden")
            loaded=load_reference_stage(stage/"stage-manifest.json",allow_controlled_test=True); self.assertEqual({card["reason"] for card in loaded["open_cards"]},{"edition_unknown","reference_catalog_entry_missing"}); self.assertEqual(loaded["affected_package_ids"],["topic-reference"])
            self.assertEqual(json.loads(self.invoke(["check","--request",str(request_path)],0).stdout)["code"],"idempotent")

            reference_file=root/"controlled-reference.txt"; reference_file.write_text("controlled test material",encoding="utf-8")
            citation_start=text.index("complete"); citation_end=text.index(" page",citation_start)+len(" page"); citation_quote=text[citation_start:citation_end]
            citation_span={"block_id":block["block_id"],"start":citation_start,"end":citation_start+len(citation_quote),"quote":citation_quote}
            exact_row={"reference_id":"controlled-exact","requirement_id":row["requirement_id"],"inventory_item_id":inventory_id,"standard_id":"complete","edition":"synthetic","clause":"source page","citation_span":citation_span,"identity_kind":"controlled","file_path":str(reference_file),"file_sha256":hashlib.sha256(reference_file.read_bytes()).hexdigest(),"file_standard_id":"complete","file_edition":"synthetic"}
            exact_catalog_path=root/"exact-catalog.json"; exact_catalog_path.write_text(json.dumps({"schema_version":"1.0","references":[exact_row]}),encoding="utf-8")
            exact_request={**request,"stage_id":"reference-exact","reference_catalog_path":str(exact_catalog_path)}
            exact_request_path=root/"reference-exact-request.json"; exact_request_path.write_text(json.dumps(exact_request),encoding="utf-8")
            self.invoke(["check","--request",str(exact_request_path)],0)
            exact_stage=manifest.parent/"workflow-stages"/"reference-exact"; exact_report=json.loads((exact_stage/"reference-report.json").read_text(encoding="utf-8"))
            self.assertEqual(exact_report["status"],"available_unreviewed"); self.assertEqual(exact_report["references"][0]["availability"],"available_unreviewed")
            self.assertTrue(exact_report["test_only"]); self.assertEqual(exact_report["evidence_kind"],"test_only")
            self.assertEqual((json.loads((exact_stage/"cards.json").read_text(encoding="utf-8"))["test_only"],json.loads((exact_stage/"cards.json").read_text(encoding="utf-8"))["evidence_kind"]),(True,"test_only"))
            loaded_exact=load_reference_stage(exact_stage/"stage-manifest.json",allow_controlled_test=True); self.assertEqual(loaded_exact["reference_report"]["status"],"available_unreviewed"); self.assertTrue(loaded_exact["test_only"]); self.assertEqual(loaded_exact["evidence_kind"],"test_only"); self.assertEqual(loaded_exact["affected_package_ids"],["topic-reference"])

            wrong_catalog_path=root/"wrong-edition-catalog.json"; wrong_catalog_path.write_text(json.dumps({"schema_version":"1.0","references":[{**exact_row,"file_edition":"other"}]}),encoding="utf-8")
            wrong_request={**exact_request,"stage_id":"reference-wrong-edition","reference_catalog_path":str(wrong_catalog_path)}
            wrong_request_path=root/"reference-wrong-edition-request.json"; wrong_request_path.write_text(json.dumps(wrong_request),encoding="utf-8")
            self.invoke(["check","--request",str(wrong_request_path)],0)
            wrong_report=json.loads((manifest.parent/"workflow-stages"/"reference-wrong-edition"/"reference-report.json").read_text(encoding="utf-8"))
            self.assertEqual(wrong_report["references"][0]["reason"],"edition_or_standard_mismatch")

            history_path=root/"original-list.json"; history_path.write_text(json.dumps({"schema_version":"1.0","items":[{"standard_id":"complete","edition":"synthetic","clause":"source page"}]}),encoding="utf-8")
            history_request={**exact_request,"stage_id":"reference-history","historical_reference_list_path":str(history_path)}
            history_request_path=root/"reference-history-request.json"; history_request_path.write_text(json.dumps(history_request),encoding="utf-8")
            self.invoke(["check","--request",str(history_request_path)],0)
            history_report=json.loads((manifest.parent/"workflow-stages"/"reference-history"/"reference-report.json").read_text(encoding="utf-8"))
            self.assertEqual(history_report["history_comparison"]["status"],"compared"); self.assertEqual(history_report["history_comparison"]["original_item_count"],1)

            reference_file.write_text("altered material",encoding="utf-8")
            mismatch_request={**exact_request,"stage_id":"reference-hash-mismatch"}
            mismatch_request_path=root/"reference-hash-mismatch-request.json"; mismatch_request_path.write_text(json.dumps(mismatch_request),encoding="utf-8")
            self.invoke(["check","--request",str(mismatch_request_path)],0)
            mismatch_report=json.loads((manifest.parent/"workflow-stages"/"reference-hash-mismatch"/"reference-report.json").read_text(encoding="utf-8"))
            self.assertEqual(mismatch_report["references"][0]["reason"],"source_file_hash_mismatch")
            changed_catalog={"schema_version":"1.0","references":[{**exact_row,"clause":"changed"}]}; exact_catalog_path.write_text(json.dumps(changed_catalog),encoding="utf-8")
            conflict=self.invoke(["check","--request",str(exact_request_path)],4); self.assertEqual(json.loads(conflict.stdout)["status"],"conflict")

if __name__=="__main__": unittest.main()
