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
            block=candidate["blocks"][0]; task_id="reference-requirements-task"
            export={"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"requirements-export","source_advance_manifest_path":str(advance_stage/"stage-manifest.json"),"candidate_stage_manifest_path":str(candidate_manifest),"block_ids":[block["block_id"]],"task_id":task_id,"task_kind":"requirements","source_mode":"ready","expected_producer":{"model":"gpt-6.1-sol","effort":"high","role":"extractor"},"allow_controlled_test":True}
            export_path=root/"requirements-export.json"; export_path.write_text(json.dumps(export),encoding="utf-8")
            env=os.environ.copy(); env["PYTHONPATH"]=os.pathsep.join([str(ROOT/"scripts"),env.get("PYTHONPATH","")])
            def run(script:Path,args:list[str])->subprocess.CompletedProcess[str]:
                p=subprocess.run([sys.executable,"-X","utf8",str(script),*args],cwd=ROOT,capture_output=True,text=True,encoding="utf-8",env=env)
                self.assertEqual(p.returncode,0,p.stdout+p.stderr); return p
            run(ROOT/"scripts"/"requirements_draft.py",["export","--request",str(export_path)])
            task_dir=manifest.parent/"workflow-stages"/"requirements-export"; task=json.loads((task_dir/"task.json").read_text(encoding="utf-8"))
            text=block["original_text"]; quote=text[:1]
            extracted={"requirements":[{"block_id":block["block_id"],"source_spans":[{"block_id":block["block_id"],"start":0,"end":1,"quote":quote}],"summary":"Potential standard reference","requirement_level":"mandatory","applicability":"applicable","fields":[{"name":"citation","source_spans":[{"block_id":block["block_id"],"start":0,"end":1,"quote":quote}]}],"conditions":[],"exceptions":[],"risk_tier":"unknown","rationale":"Requires review","topic_id":"topic-reference","test_item_ids":["item-reference"]}]}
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
            self.assertEqual(cards["cards"][0]["affected_requirement_ids"],[row["requirement_id"]]); self.assertEqual(cards["cards"][0]["affected_package_ids"],["topic-reference"])
            sys.path.insert(0,str(ROOT/"scripts")); from reference_check import load_reference_stage
            loaded=load_reference_stage(stage/"stage-manifest.json",allow_controlled_test=True); self.assertEqual(len(loaded["open_cards"]),1); self.assertEqual(loaded["affected_package_ids"],["topic-reference"])

if __name__=="__main__": unittest.main()
