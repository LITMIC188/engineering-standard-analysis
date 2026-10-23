from __future__ import annotations
import os, subprocess, sys, unittest, json, hashlib, tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
CLI=ROOT/"scripts"/"semantic_review.py"
class SemanticReviewCliTests(unittest.TestCase):
    def invoke(self,command,request,expected):
        env=os.environ.copy(); env["PYTHONPATH"]=os.pathsep.join([str(ROOT/"scripts"),env.get("PYTHONPATH","")])
        p=subprocess.run([sys.executable,"-X","utf8",str(CLI),command,"--request",str(request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8",env=env)
        self.assertEqual(p.returncode,expected,p.stdout+p.stderr)
        return json.loads(p.stdout)
    def invoke_unchecked(self,command,request):
        env=os.environ.copy(); env["PYTHONPATH"]=os.pathsep.join([str(ROOT/"scripts"),env.get("PYTHONPATH","")])
        return subprocess.run([sys.executable,"-X","utf8",str(CLI),command,"--request",str(request)],cwd=ROOT,capture_output=True,text=True,encoding="utf-8",env=env)
    def test_cli_exposes_export_and_import(self):
        env=os.environ.copy(); env["PYTHONPATH"]=os.pathsep.join([str(ROOT/"scripts"),env.get("PYTHONPATH","")])
        p=subprocess.run([sys.executable,"-X","utf8",str(CLI),"--help"],cwd=ROOT,capture_output=True,text=True,encoding="utf-8",env=env)
        self.assertEqual(p.returncode,0,p.stdout+p.stderr)
        self.assertIn("export",p.stdout); self.assertIn("import",p.stdout)

    def test_export_rejects_articles_from_another_job_manifest(self):
        from tests.workflow_fixtures import prepare_ready_source
        from tests.test_draft_articles_cli import DraftArticlesCliTests
        with tempfile.TemporaryDirectory(prefix="esa-semantic-cross-job-") as tmp:
            root=Path(tmp); a=root/"a"; b=root/"b"; a.mkdir(); b.mkdir()
            ma,ca,aa,da=prepare_ready_source(a,source_pages=[["Source A says pressure shall be 5 bar."]])
            mb,cb,ab,db=prepare_ready_source(b,source_pages=[["Source B says pressure shall be 9 bar."]])
            block=da["blocks"][0]; ar=a/"articles.json"; ar.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(ma),"stage_id":"articles-a","candidate_stage_manifest_path":str(ca),"source_advance_manifest_path":str(aa),"translation_stage_manifest_paths":[],"expected_block_ids":[block["block_id"]],"allow_controlled_test":True}),encoding="utf-8")
            DraftArticlesCliTests().invoke(ar,0); article=ma.parent/"workflow-stages"/"articles-a"/"stage-manifest.json"
            req=b/"wrong-job.json"; req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(mb),"stage_id":"semantic-wrong-job","articles_stage_manifest_path":str(article),"block_ids":[block["block_id"]],"context_block_ids":[],"task_id":"wrong-job-task","expected_producer":{"model":"fixture-model","effort":"medium","role":"reviewer"},"allow_controlled_test":True}),encoding="utf-8")
            response=self.invoke("export",req,3); self.assertEqual(response["code"],"semantic_job_mismatch")

    def test_identical_findings_on_distinct_blocks_remain_separate_cards(self):
        from tests.workflow_fixtures import prepare_ready_source, import_controlled_translation
        from tests.test_draft_articles_cli import DraftArticlesCliTests
        from job_contract import canonical_json
        from workflow_contract import workflow_stage_sha256
        with tempfile.TemporaryDirectory(prefix="esa-semantic-distinct-blocks-") as tmp:
            root=Path(tmp); manifest,candidate,advance,data=prepare_ready_source(root,source_pages=[["Pressure shall be 5 bar."],["Pressure shall be 5 bar."]]); blocks=data["blocks"]
            translations=[import_controlled_translation(root,manifest,candidate,advance,b,"压力必须为 5 bar。",suffix=f"same-{i}") for i,b in enumerate(blocks)]
            ar=root/"articles.json"; ar.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"articles-two","candidate_stage_manifest_path":str(candidate),"source_advance_manifest_path":str(advance),"translation_stage_manifest_paths":[str(x) for x in translations],"expected_block_ids":[b["block_id"] for b in blocks],"allow_controlled_test":True}),encoding="utf-8")
            DraftArticlesCliTests().invoke(ar,0); article=manifest.parent/"workflow-stages"/"articles-two"/"stage-manifest.json"
            export=root/"export.json"; export.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-two-export","articles_stage_manifest_path":str(article),"block_ids":[b["block_id"] for b in blocks],"context_block_ids":[],"task_id":"semantic-two-task","expected_producer":{"model":"fixture-model","effort":"medium","role":"reviewer"},"allow_controlled_test":True}),encoding="utf-8")
            self.invoke("export",export,0); taskdir=manifest.parent/"workflow-stages"/"semantic-two-export"; task=json.loads((taskdir/"task.json").read_text(encoding="utf-8"))
            results=[]
            for b in task["blocks"]:
                text=b["original_text"]; trans=b["translation"]
                f={"category":"obligation","source_span":{"start":0,"end":8,"quote":text[:8]},"translation_span":{"start":0,"end":4,"quote":trans[:4]},"rationale":"shall strength differs","evidence_refs":[{"kind":"block","block_id":b["block_id"]}]}
                results.append({"block_id":b["block_id"],"status":"checked","findings":[f,{**f,"rationale":"  SHALL strength   differs "}]})
            result_body={"blocks":results}; tracebase={"task_ref":"codex-agent:two-block-fixture","turn_or_call_id":"call-two","model":"fixture-model","effort":"medium","task_id":task["task_id"],"task_kind":"semantic_review","request_sha256":task["request_sha256"],"result_content_sha256":hashlib.sha256(canonical_json(result_body)).hexdigest(),"evidence_kind":"test_only"}
            raw=root/"raw.json"; raw.write_bytes(canonical_json(tracebase)); trace={"schema_version":"1.0","capture_method":"codex_subagent_tool",**tracebase,"captured_at":"2026-10-23T00:00:00Z","raw_record":{"path":str(raw),"sha256":hashlib.sha256(raw.read_bytes()).hexdigest()}}
            tracepath=root/"trace.json"; tracepath.write_bytes(canonical_json(trace)); ref={"kind":"codex_task_trace","path":str(tracepath),"sha256":hashlib.sha256(tracepath.read_bytes()).hexdigest()}; result={"schema_version":"1.0","task_id":task["task_id"],"task_kind":"semantic_review","request_sha256":task["request_sha256"],"input_sha256":task["input_sha256"],"producer":{"execution_kind":"controlled_test","model":"fixture-model","effort":"medium","task_ref":tracebase["task_ref"]},"result":result_body,"evidence_refs":[ref]}
            resultpath=root/"result.json"; resultpath.write_bytes(canonical_json(result)); imp=root/"import.json"; imp.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-two-import","task_stage_manifest_path":str(taskdir/"stage-manifest.json"),"result_path":str(resultpath),"attempt_id":"attempt-two","allow_controlled_test":True}),encoding="utf-8")
            self.invoke("import",imp,0); out=manifest.parent/"workflow-stages"/"semantic-two-import"; carddoc=json.loads((out/"cards.json").read_text(encoding="utf-8")); self.assertEqual({c["block_id"] for c in carddoc["cards"]},{b["block_id"] for b in blocks}); self.assertEqual(len(carddoc["cards"]),2); self.assertTrue(all(len(c["entry_refs"])==1 and len(c["evidence_refs"])==1 for c in carddoc["cards"]))
            cards_path=out/"cards.json"; altered=json.loads(cards_path.read_text(encoding="utf-8")); altered["cards"][0]["rationale"]="untrusted tampering"; cards_path.write_bytes(canonical_json(altered)); sm=out/"stage-manifest.json"; manifest_value=json.loads(sm.read_text(encoding="utf-8")); next(o for o in manifest_value["outputs"] if o["path"]=="cards.json")["sha256"]=hashlib.sha256(cards_path.read_bytes()).hexdigest(); manifest_value["manifest_sha256"]=workflow_stage_sha256(manifest_value); sm.write_bytes(canonical_json(manifest_value))
            from semantic_review import load_semantic_stage
            from workflow_contract import WorkflowError
            with self.assertRaises(WorkflowError): load_semantic_stage(sm,allow_controlled_test=True)
            from semantic_review import load_semantic_stage
            from workflow_contract import WorkflowError
            with self.assertRaises(WorkflowError): load_semantic_stage(sm,allow_controlled_test=True)

    def test_export_import_deduplicates_exact_findings_and_keeps_controlled_evidence_test_only(self):
        from tests.workflow_fixtures import prepare_ready_source, import_controlled_translation
        sys.path.insert(0,str(ROOT/"scripts")); from job_contract import canonical_json
        from tests.test_draft_articles_cli import DraftArticlesCliTests
        with tempfile.TemporaryDirectory(prefix="esa-semantic-review-") as tmp:
            root=Path(tmp); manifest,candidate,advance,data=prepare_ready_source(root); block=data["blocks"][0]
            translation=import_controlled_translation(root,manifest,candidate,advance,block,"必须保持 5 bar。")
            artreq=root/"articles.json"; artreq.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"articles-sem","candidate_stage_manifest_path":str(candidate),"source_advance_manifest_path":str(advance),"translation_stage_manifest_paths":[str(translation)],"expected_block_ids":[block["block_id"]],"allow_controlled_test":True}),encoding="utf-8")
            DraftArticlesCliTests().invoke(artreq,0); article_stage=manifest.parent/"workflow-stages"/"articles-sem"/"stage-manifest.json"
            exp=root/"export.json"; exp.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-export","articles_stage_manifest_path":str(article_stage),"block_ids":[block["block_id"]],"context_block_ids":[],"task_id":"sem-task","expected_producer":{"model":"fixture-model","effort":"medium","role":"reviewer"},"allow_controlled_test":True}),encoding="utf-8")
            self.invoke("export",exp,0); taskdir=manifest.parent/"workflow-stages"/"semantic-export"; task=json.loads((taskdir/"task.json").read_text(encoding="utf-8"))
            self.assertNotIn("rationale",task["blocks"][0]); self.assertEqual(task["blocks"][0]["translation"],"必须保持 5 bar。")
            src=task["blocks"][0]["original_text"]; dst=task["blocks"][0]["translation"]
            finding={"category":"obligation","source_span":{"start":0,"end":4,"quote":src[:4]},"translation_span":{"start":0,"end":2,"quote":dst[:2]},"rationale":"shall changed to must","evidence_refs":[{"kind":"task_block","block_id":block["block_id"]}]}
            result_body={"blocks":[{"block_id":block["block_id"],"status":"checked","findings":[finding,{**finding,"rationale":"  SHALL changed   to MUST "}]}]}
            tracebase={"task_ref":"codex-agent:fixture","turn_or_call_id":"call1","model":"fixture-model","effort":"medium","task_id":"sem-task","task_kind":"semantic_review","request_sha256":task["request_sha256"],"result_content_sha256":hashlib.sha256(canonical_json(result_body)).hexdigest(),"evidence_kind":"test_only"}
            raw=root/"raw.json"; raw.write_bytes(canonical_json(tracebase)); trace={"schema_version":"1.0","capture_method":"codex_subagent_tool",**tracebase,"captured_at":"2026-10-23T00:00:00Z","raw_record":{"path":str(raw),"sha256":hashlib.sha256(raw.read_bytes()).hexdigest()}}
            tr=root/"trace.json"; tr.write_bytes(canonical_json(trace)); ref={"kind":"codex_task_trace","path":str(tr),"sha256":hashlib.sha256(tr.read_bytes()).hexdigest()}
            result={"schema_version":"1.0","task_id":"sem-task","task_kind":"semantic_review","request_sha256":task["request_sha256"],"input_sha256":task["input_sha256"],"producer":{"execution_kind":"controlled_test","model":"fixture-model","effort":"medium","task_ref":"codex-agent:fixture"},"result":result_body,"evidence_refs":[ref]}
            invalid_raw=root/"raw-array.json"; invalid_raw.write_text("[]",encoding="utf-8"); invalid_trace={**trace,"raw_record":{"path":str(invalid_raw),"sha256":hashlib.sha256(invalid_raw.read_bytes()).hexdigest()}}; invalid_trace_path=root/"trace-array.json"; invalid_trace_path.write_bytes(canonical_json(invalid_trace)); invalid_result={**result,"evidence_refs":[{"kind":"codex_task_trace","path":str(invalid_trace_path),"sha256":hashlib.sha256(invalid_trace_path.read_bytes()).hexdigest()}]}; invalid_result_path=root/"result-array.json"; invalid_result_path.write_bytes(canonical_json(invalid_result)); invalid_req=root/"import-array.json"; invalid_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-import-array","task_stage_manifest_path":str(taskdir/"stage-manifest.json"),"result_path":str(invalid_result_path),"attempt_id":"invalid-raw","allow_controlled_test":True}),encoding="utf-8")
            invalid_proc=self.invoke_unchecked("import",invalid_req); self.assertEqual(invalid_proc.returncode,3,invalid_proc.stdout+invalid_proc.stderr); self.assertEqual(json.loads(invalid_proc.stdout)["code"],"invalid_json_shape",invalid_proc.stdout)
            resultpath=root/"result.json"; partial_resultpath=root/"partial-result.json"; no_trace={**result,"evidence_refs":[]}; partial_resultpath.write_bytes(canonical_json(no_trace)); imp_partial=root/"import-partial.json"; imp_partial.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-import-partial","task_stage_manifest_path":str(taskdir/"stage-manifest.json"),"result_path":str(partial_resultpath),"attempt_id":"partial-1","allow_controlled_test":True}),encoding="utf-8")
            self.invoke("import",imp_partial,0); partial=manifest.parent/"workflow-stages"/"semantic-import-partial"; partial_report=json.loads((partial/"semantic-report.json").read_text(encoding="utf-8")); self.assertEqual(partial_report["blocks"][0]["status"],"unresolved"); self.assertEqual(partial_report["execution_evidence_status"],"not_observed")
            from semantic_review import load_semantic_stage
            partial_loaded=load_semantic_stage(partial/"stage-manifest.json",allow_controlled_test=True); self.assertEqual(partial_loaded["input_kind"],"synthetic")
            resultpath.write_bytes(canonical_json(result)); imp=root/"import.json"; imp.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-import","task_stage_manifest_path":str(taskdir/"stage-manifest.json"),"result_path":str(resultpath),"attempt_id":"a1","allow_controlled_test":True}),encoding="utf-8")
            self.invoke("import",imp,0); out=manifest.parent/"workflow-stages"/"semantic-import"; cards=json.loads((out/"cards.json").read_text(encoding="utf-8")); self.assertEqual(len(cards["cards"]),1); self.assertTrue(cards["test_only"])
            repeat=root/"repeat.json"; repeat.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-import-repeat","task_stage_manifest_path":str(taskdir/"stage-manifest.json"),"result_path":str(resultpath),"attempt_id":"a1","allow_controlled_test":True}),encoding="utf-8")
            repeat_proc=self.invoke_unchecked("import",repeat); repeated=json.loads(repeat_proc.stdout)
            changed={**result,"result":{"blocks":[{**result_body["blocks"][0],"findings":[{**finding,"rationale":"different valid semantic result"}]}]}}
            changed_raw={**tracebase,"turn_or_call_id":"call2","result_content_sha256":hashlib.sha256(canonical_json(changed["result"])).hexdigest()}; changed_raw_path=root/"raw-changed.json"; changed_raw_path.write_bytes(canonical_json(changed_raw)); changed_trace={"schema_version":"1.0","capture_method":"codex_subagent_tool",**changed_raw,"captured_at":"2026-10-23T00:01:00Z","raw_record":{"path":str(changed_raw_path),"sha256":hashlib.sha256(changed_raw_path.read_bytes()).hexdigest()}}; changed_trace_path=root/"trace-changed.json"; changed_trace_path.write_bytes(canonical_json(changed_trace)); changed["evidence_refs"]=[{"kind":"codex_task_trace","path":str(changed_trace_path),"sha256":hashlib.sha256(changed_trace_path.read_bytes()).hexdigest()}]; changed_path=root/"result-changed.json"; changed_path.write_bytes(canonical_json(changed)); conflict_req=root/"different-attempt.json"; conflict_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-import-conflict","task_stage_manifest_path":str(taskdir/"stage-manifest.json"),"result_path":str(changed_path),"attempt_id":"a2","allow_controlled_test":True}),encoding="utf-8")
            conflict_proc=self.invoke_unchecked("import",conflict_req); conflict=json.loads(conflict_proc.stdout)
            self.assertEqual((repeat_proc.returncode,repeated["code"]),(0,"idempotent")); self.assertFalse((manifest.parent/"workflow-stages"/"semantic-import-repeat").exists()); self.assertTrue((manifest.parent/"workflow-stages"/"semantic-import"/"stage-manifest.json").is_file())
            self.assertEqual((conflict_proc.returncode,conflict["code"]),(4,"attempt_conflict")); self.assertFalse((manifest.parent/"workflow-stages"/"semantic-import-conflict").exists())
            from semantic_review import load_semantic_stage
            loaded=load_semantic_stage(out/"stage-manifest.json",allow_controlled_test=True); self.assertTrue(loaded["test_only"]); self.assertEqual(loaded["input_kind"],"synthetic"); self.assertEqual(loaded["report"]["input_kind"],"synthetic"); self.assertEqual(loaded["unresolved_block_ids"],[])
            from workflow_contract import workflow_stage_sha256, WorkflowError
            cards_path=out/"cards.json"; tampered=json.loads(cards_path.read_text(encoding="utf-8")); tampered["cards"][0]["rationale"]="changed but re-signed"; cards_path.write_bytes(canonical_json(tampered)); saved_manifest=out/"stage-manifest.json"; saved_record=json.loads(saved_manifest.read_text(encoding="utf-8")); next(o for o in saved_record["outputs"] if o["path"]=="cards.json")["sha256"]=hashlib.sha256(cards_path.read_bytes()).hexdigest(); saved_record["manifest_sha256"]=workflow_stage_sha256(saved_record); saved_manifest.write_bytes(canonical_json(saved_record))
            with self.assertRaises(WorkflowError): load_semantic_stage(saved_manifest,allow_controlled_test=True)
if __name__=="__main__": unittest.main()
