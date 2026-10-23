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
    def test_cli_exposes_export_and_import(self):
        env=os.environ.copy(); env["PYTHONPATH"]=os.pathsep.join([str(ROOT/"scripts"),env.get("PYTHONPATH","")])
        p=subprocess.run([sys.executable,"-X","utf8",str(CLI),"--help"],cwd=ROOT,capture_output=True,text=True,encoding="utf-8",env=env)
        self.assertEqual(p.returncode,0,p.stdout+p.stderr)
        self.assertIn("export",p.stdout); self.assertIn("import",p.stdout)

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
            resultpath=root/"result.json"; resultpath.write_bytes(canonical_json(result)); imp=root/"import.json"; imp.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-import","task_stage_manifest_path":str(taskdir/"stage-manifest.json"),"result_path":str(resultpath),"attempt_id":"a1","allow_controlled_test":True}),encoding="utf-8")
            self.invoke("import",imp,0); out=manifest.parent/"workflow-stages"/"semantic-import"; cards=json.loads((out/"cards.json").read_text(encoding="utf-8")); self.assertEqual(len(cards["cards"]),1); self.assertTrue(cards["test_only"])
            from semantic_review import load_semantic_stage
            loaded=load_semantic_stage(out/"stage-manifest.json",allow_controlled_test=True); self.assertTrue(loaded["test_only"]); self.assertEqual(loaded["unresolved_block_ids"],[])
            result["evidence_refs"]=[]; no_trace=root/"no-trace.json"; no_trace.write_bytes(canonical_json(result))
            imp2=root/"import-no-trace.json"; imp2.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"semantic-import-no-trace","task_stage_manifest_path":str(taskdir/"stage-manifest.json"),"result_path":str(no_trace),"attempt_id":"a2","allow_controlled_test":True}),encoding="utf-8")
            self.invoke("import",imp2,0); unresolved=manifest.parent/"workflow-stages"/"semantic-import-no-trace"; unresolved_report=json.loads((unresolved/"semantic-report.json").read_text(encoding="utf-8")); self.assertEqual(unresolved_report["blocks"][0]["status"],"unresolved"); self.assertEqual(unresolved_report["execution_evidence_status"],"not_observed")
if __name__=="__main__": unittest.main()
