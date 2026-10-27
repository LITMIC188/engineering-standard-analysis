"""Public quality-control event chain and pause isolation behavior."""
import hashlib, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
CLI=ROOT/"scripts"/"quality_control.py"
class QualityControlCliTests(unittest.TestCase):
 def invoke(self, cli, args, expected):
  env=os.environ.copy(); env["PYTHONPATH"]=str(ROOT/"scripts")+os.pathsep+env.get("PYTHONPATH","")
  r=subprocess.run([sys.executable,"-X","utf8",str(cli),*args],cwd=ROOT,env=env,capture_output=True,text=True)
  self.assertEqual(r.returncode,expected,r.stdout+r.stderr); return json.loads(r.stdout)
 def event_fixture(self,root,*,stage_kind="source",defect="number",population_count=3):
  from tests.test_sampling_cli import SamplingCliTests
  helper=SamplingCliTests()
  if stage_kind=="source":
   manifest,candidate,review=helper.prepare_reviewed_source(root,population_count)
   _,target=helper.invoke(root,manifest,candidate,review,"sample-control",stage_kind="source")
   target_manifest=candidate
  else:
   from tests.workflow_fixtures import prepare_ready_source,import_controlled_translation
   from tests.test_draft_articles_cli import DraftArticlesCliTests
   manifest,candidate,advance,candidate_data=prepare_ready_source(root)
   block=candidate_data["blocks"][0]
   translation=import_controlled_translation(root,manifest,candidate,advance,block,"Pressure >= 5 bar; H2O; P=5.")
   draft_helper=DraftArticlesCliTests(); articles_request=draft_helper.request(root,manifest,candidate,advance,[b["block_id"] for b in candidate_data["blocks"]],translations=[str(translation)])
   draft_helper.invoke(articles_request,0)
   articles=manifest.parent/"workflow-stages"/"articles-001"/"stage-manifest.json"
   advance_record=json.loads(advance.read_text(encoding="utf-8")); review=Path(next(i["path"] for i in advance_record["inputs"] if i["role"]=="review_stage_manifest"))
   _,target=helper.invoke(root,manifest,candidate,review,"sample-control",stage_kind="translation",articles=articles)
   target_manifest=articles
  stage_manifest=target/"stage-manifest.json"; plan=json.loads((target/"sampling-plan.json").read_text(encoding="utf-8"))
  target_record=json.loads(target_manifest.read_text(encoding="utf-8"))
  evidence=root/"evidence.txt"; evidence.write_text("controlled evidence",encoding="utf-8")
  payload={"schema_version":"1.0","manifest_path":str(manifest),"event_id":"event-1","stage_kind":stage_kind,"phase_revision":target_record["manifest_sha256"],"population_sha256":plan["population_sha256"],"sampling_plan_sha256":hashlib.sha256((target/"sampling-plan.json").read_bytes()).hexdigest(),"sampling_stage_manifest_path":str(stage_manifest),"target_stage_manifest_path":str(target_manifest),"item_id":plan["union_ids"][0],"defect_type":defect,"evidence":{"path":str(evidence),"sha256":hashlib.sha256(evidence.read_bytes()).hexdigest()},"actor":"synthetic-test-actor","occurred_at":"2026-10-23T00:00:00Z","evidence_kind":"test_only"}
  request=root/"quality-record.json"; request.write_text(json.dumps(payload),encoding="utf-8")
  status=root/"quality-status.json"; status.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":stage_kind}),encoding="utf-8")
  return manifest,request,status,payload,target/"stage-manifest.json"
 def test_source_defect_propagates_and_identical_record_is_idempotent(self):
  with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
   root=Path(td); manifest,request,status,payload,sampling_stage=self.event_fixture(root)
   out=self.invoke(CLI,["record","--request",str(request)],0); self.assertEqual(out["code"],"recorded")
   self.assertEqual(self.invoke(CLI,["record","--request",str(request)],0)["code"],"idempotent")
   state=self.invoke(CLI,["status","--request",str(status)],0); self.assertTrue(state["paused"])
   for stage in ("source","translation","requirements"):
    status.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":stage}),encoding="utf-8")
    self.assertTrue(self.invoke(CLI,["status","--request",str(status)],0)["paused"])
   lock=Path(payload["manifest_path"]).parent/"control-events"/".write.lock"; lock.write_text("held",encoding="utf-8")
   self.assertEqual(self.invoke(CLI,["status","--request",str(status)],2)["code"],"control_lock_held")
   lock.unlink()
   (Path(payload["manifest_path"]).parent/"control-events"/"event-1"/"event.json").write_text("{}",encoding="utf-8")
   self.assertEqual(self.invoke(CLI,["status","--request",str(status)],2)["code"],"control_chain_invalid")
 def test_paused_stage_rejects_new_exports_and_old_imports(self):
  from tests.test_sampling_cli import SamplingCliTests
  from tests.test_source_advance_cli import SourceAdvanceCliTests
  with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
   root=Path(td); helper=SamplingCliTests(); manifest,candidate,review=helper.prepare_reviewed_source(root,3)
   candidate_doc=json.loads((candidate.parent/"candidates.json").read_text(encoding="utf-8")); block_id=candidate_doc["blocks"][0]["block_id"]
   adv_req=root/"advance.json"; adv_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"advance-control","candidate_stage_manifest_path":str(candidate),"review_stage_manifest_path":str(review),"allow_controlled_test":True}),encoding="utf-8")
   self.invoke(ROOT/"scripts"/"source_advance.py",["advance","--request",str(adv_req)],0)
   advance=manifest.parent/"source-stages"/"advance-control"/"stage-manifest.json"
   export=root/"export.json"; payload={"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"task-before-pause","source_advance_manifest_path":str(advance),"candidate_stage_manifest_path":str(candidate),"block_ids":[block_id],"task_id":"task-before-pause","context_block_ids":[],"task_kind":"translation","expected_producer":{"model":"gpt-6.1-sol","effort":"high","role":"translator"},"allow_controlled_test":True}; export.write_text(json.dumps(payload),encoding="utf-8")
   self.invoke(ROOT/"scripts"/"workflow_task.py",["export","--request",str(export)],0)
   task_stage=manifest.parent/"workflow-stages"/"task-before-pause"/"stage-manifest.json"
   import_req=root/"import.json"; import_req.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_id":"import-after-pause","task_stage_manifest_path":str(task_stage),"result_path":str(root/"missing-result.json"),"attempt_id":"attempt-1","allow_controlled_test":True}),encoding="utf-8")
   _,sample_dir=helper.invoke(root,manifest,candidate,review,"sample-before-pause",stage_kind="source")
   plan=json.loads((sample_dir/"sampling-plan.json").read_text(encoding="utf-8")); target_record=json.loads(candidate.read_text(encoding="utf-8"))
   evidence=root/"number-evidence.txt"; evidence.write_text("controlled number defect",encoding="utf-8")
   record=root/"record-before-pause.json"; record.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"event_id":"pause-number","stage_kind":"source","phase_revision":target_record["manifest_sha256"],"population_sha256":plan["population_sha256"],"sampling_plan_sha256":hashlib.sha256((sample_dir/"sampling-plan.json").read_bytes()).hexdigest(),"sampling_stage_manifest_path":str(sample_dir/"stage-manifest.json"),"target_stage_manifest_path":str(candidate),"item_id":plan["union_ids"][0],"defect_type":"number","evidence":{"path":str(evidence),"sha256":hashlib.sha256(evidence.read_bytes()).hexdigest()},"actor":"synthetic-test-actor","occurred_at":"2026-10-23T00:00:00Z","evidence_kind":"test_only"}),encoding="utf-8")
   self.invoke(CLI,["record","--request",str(record)],0)
   self.assertEqual(self.invoke(ROOT/"scripts"/"workflow_task.py",["export","--request",str(export)],2)["code"],"quality_paused")
   changed={**payload,"stage_id":"task-after-pause","task_id":"task-after-pause"}; export.write_text(json.dumps(changed),encoding="utf-8")
   self.assertEqual(self.invoke(ROOT/"scripts"/"workflow_task.py",["export","--request",str(export)],2)["code"],"quality_paused")
   self.assertEqual(self.invoke(ROOT/"scripts"/"workflow_task.py",["import","--request",str(import_req)],2)["code"],"quality_paused")
 def test_formatting_records_without_pause_and_unknown_pauses(self):
  with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
   root=Path(td); manifest,request,status,payload,_=self.event_fixture(root,defect="formatting")
   self.invoke(CLI,["record","--request",str(request)],0)
   self.assertFalse(self.invoke(CLI,["status","--request",str(status)],0)["paused"])
   payload.update(event_id="event-unknown",defect_type="unknown"); request.write_text(json.dumps(payload),encoding="utf-8")
   self.invoke(CLI,["record","--request",str(request)],0)
   self.assertTrue(self.invoke(CLI,["status","--request",str(status)],0)["paused"])
 def test_synthetic_sampling_cannot_be_relabelled_as_actual(self):
  with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
   root=Path(td); _,request,_,payload,_=self.event_fixture(root)
   payload["evidence_kind"]="actual"
   request.write_text(json.dumps(payload),encoding="utf-8")
   result=self.invoke(CLI,["record","--request",str(request)],3)
   self.assertEqual(result["code"],"quality_event_evidence_invalid")
 def test_dangling_control_root_reparse_point_fails_closed(self):
  with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
   root=Path(td); manifest,_,status,_,_=self.event_fixture(root)
   control_root=Path(manifest).parent/"control-events"
   dangling=root/"missing-control-target"
   try:
    os.symlink(dangling,control_root,target_is_directory=True)
   except (OSError,NotImplementedError) as error:
    self.skipTest(f"This Windows environment cannot create test symlinks: {error}")
   result=self.invoke(CLI,["status","--request",str(status)],2)
   self.assertEqual(result["code"],"control_chain_invalid")
 def test_event_manifest_unknown_fields_fail_closed(self):
  with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
   root=Path(td); manifest,request,status,_,_=self.event_fixture(root)
   self.invoke(CLI,["record","--request",str(request)],0)
   event_manifest=Path(manifest).parent/"control-events"/"event-1"/"manifest.json"
   saved=json.loads(event_manifest.read_text(encoding="utf-8")); saved["untrusted_extra"]=True
   event_manifest.write_text(json.dumps(saved),encoding="utf-8")
   result=self.invoke(CLI,["status","--request",str(status)],2)
   self.assertEqual(result["code"],"control_chain_invalid")
 def test_translation_defect_does_not_pause_source_only_requirements_or_other_job(self):
  from tests.test_sampling_cli import SamplingCliTests
  with tempfile.TemporaryDirectory(dir=ROOT/"tests") as td:
   root=Path(td); manifest,request,status,payload,_=self.event_fixture(root,stage_kind="translation",defect="unit")
   self.invoke(CLI,["record","--request",str(request)],0)
   status.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"requirements"}),encoding="utf-8")
   self.assertFalse(self.invoke(CLI,["status","--request",str(status)],0)["paused"])
   status.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(manifest),"stage_kind":"translation"}),encoding="utf-8")
   self.assertTrue(self.invoke(CLI,["status","--request",str(status)],0)["paused"])
   other=root/"quality-other-job"; other.mkdir()
   other_manifest,*_=SamplingCliTests().prepare_reviewed_source(other,1)
   status.write_text(json.dumps({"schema_version":"1.0","manifest_path":str(other_manifest),"stage_kind":"translation"}),encoding="utf-8")
   self.assertFalse(self.invoke(CLI,["status","--request",str(status)],0)["paused"])
if __name__=="__main__": unittest.main()
