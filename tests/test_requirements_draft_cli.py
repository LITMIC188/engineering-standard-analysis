"""Public CLI and source-span behavior for requirements drafts."""
from __future__ import annotations
import json, os, subprocess, sys, unittest
import hashlib, tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
CLI=ROOT/"scripts"/"requirements_draft.py"
class RequirementsDraftCliTests(unittest.TestCase):
    def invoke(self,args:list[str],expected:int)->subprocess.CompletedProcess[str]:
        env=os.environ.copy(); env["PYTHONPATH"]=os.pathsep.join([str(ROOT/"scripts"),env.get("PYTHONPATH","")])
        p=subprocess.run([sys.executable,"-X","utf8",str(CLI),*args],cwd=ROOT,capture_output=True,text=True,encoding="utf-8",env=env)
        evidence=os.environ.get("ESA_TEST_EVIDENCE_DIR")
        if evidence:
            with (Path(evidence)/"cli-observations.log").open("a",encoding="utf-8") as f: f.write(f"COMMAND: python -X utf8 scripts/requirements_draft.py {' '.join(args)}\nEXIT: {p.returncode}\nSTDOUT:\n{p.stdout}STDERR:\n{p.stderr}\n")
        self.assertEqual(p.returncode,expected,p.stdout+p.stderr); return p
    def test_cli_exposes_export_and_import(self)->None:
        p=self.invoke(["--help"],0); self.assertIn("export",p.stdout); self.assertIn("import",p.stdout)
    def test_nonexistent_request_is_rejected_as_json(self)->None:
        p=self.invoke(["export","--request",str(ROOT/"absent-requirements-request.json")],3)
        self.assertEqual(json.loads(p.stdout)["status"],"rejected")
    def test_ready_source_exports_imports_and_loads_an_atomic_draft(self)->None:
        from tests.test_source_advance_cli import SourceAdvanceCliTests
        sys.path.insert(0,str(ROOT/"scripts")); import job_contract
        with tempfile.TemporaryDirectory(prefix="esa-requirements-ready-") as temporary:
            root=Path(temporary); fixture=SourceAdvanceCliTests(); manifest,candidate_manifest,review_manifest,candidate=fixture.prepare_pipeline(root)
            # Supply deliberately exact source text through the source-review stage so the
            # downstream CLI handles it as a synthetic candidate; this does not claim
            # the source parser extracted these bytes from the PDF.
            candidate["blocks"][0]["original_text"]="1 Scope\nThis is a complete synthetic source page. 😀\r\nC"
            candidate["producer"]["execution_kind"]="controlled_test"
            candidate_path=candidate_manifest.parent/"candidates.json"
            candidate_path.write_text(json.dumps(candidate,ensure_ascii=False,sort_keys=True,separators=(",",":"))+"\n",encoding="utf-8")
            candidate_record=json.loads(candidate_manifest.read_text(encoding="utf-8"))
            next(output for output in candidate_record["outputs"] if output["path"]=="candidates.json")["sha256"]=hashlib.sha256(candidate_path.read_bytes()).hexdigest()
            unsigned={key:value for key,value in candidate_record.items() if key!="manifest_sha256"}
            candidate_record["manifest_sha256"]=hashlib.sha256((json.dumps(unsigned,ensure_ascii=False,sort_keys=True,separators=(",",":"))+"\n").encode("utf-8")).hexdigest()
            candidate_manifest.write_text(json.dumps(candidate_record,ensure_ascii=False,sort_keys=True,separators=(",",":"))+"\n",encoding="utf-8")
            review_request=json.loads((root/"review-request.json").read_text(encoding="utf-8")); review_request["stage_id"]="review-unicode"
            review_request_path=root/"review-unicode-request.json"; review_request_path.write_text(json.dumps(review_request),encoding="utf-8")
            reviewed=subprocess.run([sys.executable,"-X","utf8",str(ROOT/"scripts"/"source_review.py"),"--request",str(review_request_path)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8")
            self.assertEqual(reviewed.returncode,0,reviewed.stdout+reviewed.stderr)
            review_manifest=manifest.parent/"source-stages"/"review-unicode"/"stage-manifest.json"
            advance_stage,advance_response=fixture.advance(root,manifest,candidate_manifest,review_manifest,stage_id="advance-unicode",allow_controlled_test=True); self.assertEqual(advance_response["status"],"complete")
            block=candidate["blocks"][0]; task_id="req-task-1"; export_req=root/"req-export.json"
            export_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"req-export-1","source_advance_manifest_path":str(advance_stage/"stage-manifest.json"),"candidate_stage_manifest_path":str(candidate_manifest),"block_ids":[block["block_id"]],"task_id":task_id,"task_kind":"requirements","source_mode":"ready","expected_producer":{"model":"gpt-6.1-sol","effort":"high","role":"extractor"},"allow_controlled_test":True}),encoding="utf-8")
            self.invoke(["export","--request",str(export_req)],0); task_dir=manifest.parent/"workflow-stages"/"req-export-1"
            task=json.loads((task_dir/"task.json").read_text(encoding="utf-8"))
            import_req=root/"req-import.json"; result_path=root/"result.json"
            import_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"req-import-1","task_stage_manifest_path":str(task_dir/"stage-manifest.json"),"result_path":str(result_path),"attempt_id":"attempt-1","allow_controlled_test":True}),encoding="utf-8")

            def write_traced_result(result_value:dict,label:str="") ->dict:
                digest=hashlib.sha256(job_contract.canonical_json(result_value)).hexdigest()
                raw={"task_ref":"codex-agent:controlled-fixture","turn_or_call_id":"fixture-1","model":"gpt-6.1-sol","effort":"high","task_id":task_id,"task_kind":"requirements","request_sha256":task["request_sha256"],"result_content_sha256":digest,"evidence_kind":"test_only"}
                raw_path=root/f"raw{('-'+label) if label else ''}.json"; raw_path.write_bytes(job_contract.canonical_json(raw)); trace={"schema_version":"1.0","capture_method":"codex_subagent_tool",**raw,"captured_at":"2026-10-23T00:00:00Z","raw_record":{"path":str(raw_path),"sha256":hashlib.sha256(raw_path.read_bytes()).hexdigest()}}
                trace_path=root/f"trace{('-'+label) if label else ''}.json"; trace_path.write_bytes(job_contract.canonical_json(trace))
                payload={"schema_version":"1.0","task_id":task_id,"task_kind":"requirements","request_sha256":task["request_sha256"],"input_sha256":task["input_sha256"],"producer":{"execution_kind":"controlled_test","model":"gpt-6.1-sol","effort":"high","task_ref":raw["task_ref"]},"result":result_value,"evidence_refs":[{"kind":"codex_task_trace","path":str(trace_path),"sha256":hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}
                return payload

            span_emoji={"block_id":block["block_id"],"start":50,"end":51,"quote":"😀"}
            span_crlf={"block_id":block["block_id"],"start":51,"end":53,"quote":"\r\n"}
            extracted={"requirements":[{"block_id":block["block_id"],"source_spans":[span_emoji,span_crlf],"summary":"Source states a requirement","requirement_level":"mandatory","applicability":"unknown","fields":[{"name":"value","source_spans":[span_emoji]}],"conditions":[{"source_spans":[span_crlf]}],"exceptions":[],"risk_tier":"ordinary","rationale":"Applicability is not classified by the synthetic fixture","topic_id":"topic-a","test_item_ids":["item-a"]}]}
            result=write_traced_result(extracted)
            for suffix, bad_item in (
                ("bad-enum",{**extracted["requirements"][0],"requirement_level":"garbage"}),
                ("bad-risk-tier",{**extracted["requirements"][0],"risk_tier":"garbage"}),
                ("unknown-field",{**extracted["requirements"][0],"invented":True}),
            ):
                invalid_result=write_traced_result({"requirements":[bad_item]})
                result_path.write_bytes(job_contract.canonical_json(invalid_result))
                invalid_request={"schema_version":"1.0","manifest_path":str(manifest),"stage_id":f"req-import-{suffix}","task_stage_manifest_path":str(task_dir/"stage-manifest.json"),"result_path":str(result_path),"attempt_id":f"attempt-{suffix}","allow_controlled_test":True}
                invalid_request_path=root/f"{suffix}-import.json"; invalid_request_path.write_text(json.dumps(invalid_request),encoding="utf-8")
                invalid=self.invoke(["import","--request",str(invalid_request_path)],3)
                self.assertEqual(json.loads(invalid.stdout)["code"],"invalid_request_schema")
            untraced={**result,"evidence_refs":[]}; result_path.write_bytes(job_contract.canonical_json(untraced))
            waiting=self.invoke(["import","--request",str(import_req)],2); self.assertEqual(json.loads(waiting.stdout)["code"],"waiting_model")
            result_path.write_bytes(job_contract.canonical_json(result))
            for bad_span in (
                {"block_id":block["block_id"],"start":50,"end":51,"quote":"A"},
                {"block_id":block["block_id"],"start":50,"end":52,"quote":"😀"},
            ):
                bad={**extracted,"requirements":[{**extracted["requirements"][0],"source_spans":[bad_span]}]}
                result_path.write_bytes(job_contract.canonical_json(write_traced_result(bad)))
                rejected=self.invoke(["import","--request",str(import_req)],3)
                self.assertEqual(json.loads(rejected.stdout)["code"],"span_mismatch")
            result=write_traced_result(extracted)
            result_path.write_bytes(job_contract.canonical_json(result))
            tampered={**result,"result":{**extracted,"requirements":[{**extracted["requirements"][0],"summary":"tampered after trace capture"}]}}
            result_path.write_bytes(job_contract.canonical_json(tampered))
            rejected=self.invoke(["import","--request",str(import_req)],3)
            self.assertEqual(json.loads(rejected.stdout)["code"],"trace_mismatch")
            result_path.write_bytes(job_contract.canonical_json(result))
            self.invoke(["import","--request",str(import_req)],0); import_stage=manifest.parent/"workflow-stages"/"req-import-1"/"stage-manifest.json"
            # Stage ID is operational request metadata: repeating the same attempt
            # and exact traced result under another ID must remain idempotent.
            repeated_request={**json.loads(import_req.read_text(encoding="utf-8")),"stage_id":"req-import-repeat"}
            repeated_path=root/"req-import-repeat.json"; repeated_path.write_text(json.dumps(repeated_request),encoding="utf-8")
            repeated=self.invoke(["import","--request",str(repeated_path)],0)
            self.assertEqual(json.loads(repeated.stdout)["code"],"idempotent")
            self.assertFalse((manifest.parent/"workflow-stages"/"req-import-repeat").exists())
            for attempt, changed in (("attempt-other",False),("attempt-1",True)):
                conflict_request={**repeated_request,"stage_id":f"req-import-conflict-{attempt}-{changed}","attempt_id":attempt}
                conflict_path=root/f"conflict-{attempt}-{changed}.json"; conflict_path.write_text(json.dumps(conflict_request),encoding="utf-8")
                if changed:
                    changed_result={**extracted,"requirements":[{**extracted["requirements"][0],"summary":"different extracted summary"}]}
                    changed_result_path=root/"changed-result.json"
                    changed_result_path.write_bytes(job_contract.canonical_json(write_traced_result(changed_result,"changed")))
                    conflict_request["result_path"]=str(changed_result_path)
                    conflict_path.write_text(json.dumps(conflict_request),encoding="utf-8")
                conflict=self.invoke(["import","--request",str(conflict_path)],4)
                self.assertEqual(json.loads(conflict.stdout)["code"],"attempt_conflict")
            sys.path.insert(0,str(ROOT/"scripts")); from requirements_draft import load_requirements_stage
            loaded=load_requirements_stage(import_stage,allow_controlled_test=True); self.assertEqual(len(loaded["requirements"]["requirements"]),1); self.assertFalse(loaded["pass_eligible"])
            self.assertEqual({key:loaded[key] for key in ("input_kind","execution_kind","source_execution_kind","model_execution_kind","test_only","evidence_kind")},{"input_kind":"synthetic","execution_kind":"controlled_test","source_execution_kind":"controlled_test","model_execution_kind":"controlled_test","test_only":True,"evidence_kind":"test_only"})
            self.assertEqual(loaded["risk_queue"]["items"][0]["risk_tier"],"unknown")
            # A consumer must reconstruct the saved draft from the traced result, not
            # trust a self-consistently re-signed requirements/package pair.
            from workflow_contract import WorkflowError, workflow_stage_sha256
            requirements_path=import_stage.parent/"requirements.json"
            requirements_doc=json.loads(requirements_path.read_text(encoding="utf-8"))
            requirements_doc["requirements"][0]["rationale"]="tampered while preserving the source span"
            requirements_path.write_bytes(job_contract.canonical_json(requirements_doc))
            packages_path=import_stage.parent/"package-candidates.json"
            packages=json.loads(packages_path.read_text(encoding="utf-8"))
            item=requirements_doc["requirements"][0]
            package=next(p for p in packages["topics"][item["topic_id"]] if p["requirement_id"]==item["requirement_id"])
            package["content_sha256"]=hashlib.sha256(job_contract.canonical_json(item)).hexdigest()
            packages_path.write_bytes(job_contract.canonical_json(packages))
            stage_record=json.loads(import_stage.read_text(encoding="utf-8"))
            for output in stage_record["outputs"]:
                output_path=import_stage.parent/output["path"]
                output["sha256"]=hashlib.sha256(output_path.read_bytes()).hexdigest()
            stage_record["manifest_sha256"]=workflow_stage_sha256(stage_record)
            import_stage.write_bytes(job_contract.canonical_json(stage_record))
            with self.assertRaises(WorkflowError):
                load_requirements_stage(import_stage,allow_controlled_test=True)
    def test_pending_review_scope_stays_pending_and_cannot_pass(self)->None:
        from tests.test_source_advance_cli import SourceAdvanceCliTests
        sys.path.insert(0,str(ROOT/"scripts")); import job_contract
        with tempfile.TemporaryDirectory(prefix="esa-requirements-pending-") as temporary:
            root=Path(temporary); fixture=SourceAdvanceCliTests(); manifest,candidate_manifest,review_manifest,candidate=fixture.prepare_pipeline(root)
            advance_stage,advance_response=fixture.advance(root,manifest,candidate_manifest,review_manifest); self.assertEqual(advance_response["status"],"complete")
            block=candidate["blocks"][0]; task_id="pending-task-1"; export_req=root/"pending-export.json"
            export_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"pending-export-1","source_advance_manifest_path":str(advance_stage/"stage-manifest.json"),"candidate_stage_manifest_path":str(candidate_manifest),"block_ids":[block["block_id"]],"task_id":task_id,"task_kind":"requirements","source_mode":"pending_review","expected_producer":{"model":"gpt-6.1-sol","effort":"high","role":"extractor"},"allow_controlled_test":True}),encoding="utf-8")
            self.invoke(["export","--request",str(export_req)],0); task_dir=manifest.parent/"workflow-stages"/"pending-export-1"; task=json.loads((task_dir/"task.json").read_text(encoding="utf-8")); self.assertEqual(task["source_mode"],"pending_review")
            text=block["original_text"]; quote=text[:1]; extracted={"requirements":[{"block_id":block["block_id"],"source_spans":[{"block_id":block["block_id"],"start":0,"end":1,"quote":quote}],"summary":"Potential professional requirement","requirement_level":"mandatory","applicability":"applicable","fields":[{"name":"value","source_spans":[{"block_id":block["block_id"],"start":0,"end":1,"quote":quote}]}],"risk_tier":"ordinary","rationale":"Candidate source requires human confirmation","topic_id":"topic-pending","test_item_ids":["item-pending"]}]}; digest=hashlib.sha256(job_contract.canonical_json(extracted)).hexdigest()
            raw={"task_ref":"codex-agent:pending-fixture","turn_or_call_id":"pending-call","model":"gpt-6.1-sol","effort":"high","task_id":task_id,"task_kind":"requirements","request_sha256":task["request_sha256"],"result_content_sha256":digest,"evidence_kind":"test_only"}; raw_path=root/"pending-raw.json"; raw_path.write_bytes(job_contract.canonical_json(raw))
            trace={"schema_version":"1.0","capture_method":"codex_subagent_tool",**raw,"captured_at":"2026-10-23T00:00:00Z","raw_record":{"path":str(raw_path),"sha256":hashlib.sha256(raw_path.read_bytes()).hexdigest()}}; trace_path=root/"pending-trace.json"; trace_path.write_bytes(job_contract.canonical_json(trace))
            result={"schema_version":"1.0","task_id":task_id,"task_kind":"requirements","request_sha256":task["request_sha256"],"input_sha256":task["input_sha256"],"producer":{"execution_kind":"controlled_test","model":"gpt-6.1-sol","effort":"high","task_ref":raw["task_ref"]},"result":extracted,"evidence_refs":[{"kind":"codex_task_trace","path":str(trace_path),"sha256":hashlib.sha256(trace_path.read_bytes()).hexdigest()}]}; result_path=root/"pending-result.json"; result_path.write_bytes(job_contract.canonical_json(result))
            import_req=root/"pending-import.json"; import_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"pending-import-1","task_stage_manifest_path":str(task_dir/"stage-manifest.json"),"result_path":str(result_path),"attempt_id":"pending-attempt","allow_controlled_test":True}),encoding="utf-8")
            self.invoke(["import","--request",str(import_req)],0); import_stage=manifest.parent/"workflow-stages"/"pending-import-1"/"stage-manifest.json"; from requirements_draft import load_requirements_stage
            loaded=load_requirements_stage(import_stage,allow_controlled_test=True); self.assertFalse(loaded["pass_eligible"]); self.assertEqual(loaded["requirements"]["source_mode"],"pending_review"); self.assertTrue(all(row["source_status"]=="source_pending_review" for row in loaded["requirements"]["requirements"])); self.assertEqual(loaded["risk_queue"]["items"][0]["source_status"],"source_pending_review")
            self.assertEqual({key:loaded[key] for key in ("input_kind","execution_kind","source_execution_kind","model_execution_kind","test_only","evidence_kind")},{"input_kind":"synthetic","execution_kind":"controlled_test","source_execution_kind":"actual_local","model_execution_kind":"controlled_test","test_only":True,"evidence_kind":"test_only"})
if __name__=="__main__": unittest.main()
