"""Append-only quality pause records and live consumer authorization."""
from __future__ import annotations
import argparse, hashlib, json, os, re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from job_contract import ContractError, canonical_json, hash_file, is_link_or_reparse, load_json, resolve_local_path
from json_io import configure_utf8_output
from workflow_contract import WorkflowError, validate_workflow_job

SUBSTANTIVE={"number","unit","obligation","negation","condition","exception","source","reference","unknown"}
FORMATTING={"formatting"}
STAGES={"source","translation","requirements","semantic","articles","sampling","source_sampling","translation_sampling","staging","vault","signoff","history"}

def _hash(value: Any)->str: return hashlib.sha256(canonical_json(value)).hexdigest()
def _safe_event_id(value:str)->bool:
 if not isinstance(value,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}",value) or value.endswith(("."," ")): return False
 return value.split(".",1)[0].upper() not in {"CON","PRN","AUX","NUL",*(f"COM{i}" for i in range(1,10)),*(f"LPT{i}" for i in range(1,10))}
def _load_chain(job:dict[str,Any], *, allow_writer_lock:bool=False)->list[dict[str,Any]]:
 root=Path(job["job_dir"])/"control-events"
 if is_link_or_reparse(root): raise WorkflowError("control_chain_invalid","Quality control event directory is unsafe.")
 if not root.exists(): return []
 try: root=resolve_local_path(str(root),require_exists=True)
 except ContractError as error: raise WorkflowError("control_chain_invalid","Quality control event directory is unsafe.") from error
 if not root.is_dir() or is_link_or_reparse(root): raise WorkflowError("control_chain_invalid","Quality control event directory is unsafe.")
 lock=root/".write.lock"
 if is_link_or_reparse(lock): raise WorkflowError("control_chain_invalid","Quality writer lock cannot be a link or reparse point.")
 if lock.exists() and not allow_writer_lock: raise WorkflowError("control_lock_held","A quality-control writer lock exists; manual inspection is required.")
 rows=[]
 for directory in root.iterdir():
  if directory.name==".write.lock": continue
  if not _safe_event_id(directory.name) or not directory.is_dir() or is_link_or_reparse(directory): raise WorkflowError("control_chain_invalid","Unexpected quality event path.")
  manifest_path=directory/"manifest.json"; event_path=directory/"event.json"
  if set(item.name for item in directory.iterdir())!={"manifest.json","event.json"} or any(is_link_or_reparse(item) for item in (manifest_path,event_path)) or not manifest_path.is_file() or not event_path.is_file(): raise WorkflowError("control_chain_invalid","Quality event is missing its final manifest or event.")
  try: manifest=load_json(manifest_path); event=load_json(event_path)
  except (ContractError,OSError,ValueError,TypeError) as error: raise WorkflowError("control_chain_invalid","Quality event files are unreadable or malformed.") from error
  from workflow_contract import validate_workflow_document
  try: validate_workflow_document(manifest,"quality_control_event_manifest")
  except Exception as error: raise WorkflowError("control_chain_invalid","Quality event manifest schema is invalid.") from error
  if manifest.get("event_id")!=directory.name:
   raise WorkflowError("control_chain_invalid","Quality event manifest does not match its directory.")
  try: validate_workflow_document(event,"quality_control_event")
  except Exception as error: raise WorkflowError("control_chain_invalid","Quality event schema is invalid.") from error
  identity=job["manifest"]
  if any(event.get(key)!=identity.get(key) for key in ("job_id","input_identity","standard_id","edition","source_sha256")):
   raise WorkflowError("control_chain_invalid","Quality event is bound to a different registration.")
  try: _validate_event_references(event,job)
  except WorkflowError as error: raise WorkflowError("control_chain_invalid",f"Quality event references failed integrity validation ({error.code}).") from error
  except (ContractError,OSError,ValueError,KeyError,TypeError) as error: raise WorkflowError("control_chain_invalid","Quality event references failed integrity validation (artifact or schema error).") from error
  if manifest!={"schema_version":"1.0","event_id":directory.name,"event_sha256":hash_file(event_path)} or event.get("event_id")!=directory.name or event.get("event_sha256")!=_hash({k:v for k,v in event.items() if k!="event_sha256"}):
   raise WorkflowError("control_chain_invalid","Quality event integrity check failed.")
  rows.append(event)
 rows.sort(key=lambda e:e.get("sequence",0))
 previous="0"*64
 for n,event in enumerate(rows,1):
  if isinstance(event.get("sequence"),bool) or event.get("sequence")!=n or event.get("previous_event_sha256")!=previous: raise WorkflowError("control_chain_invalid","Quality event chain contains a gap, duplicate, or fork.")
  previous=event["event_sha256"]
 return rows

def _sampling_reference(path:Path,job:dict[str,Any])->tuple[dict[str,Any],dict[str,Any]]:
 from sampling import validate_sampling_stage_for_control
 stage_result=validate_sampling_stage_for_control(path)
 stage=stage_result["stage"]
 if any(stage["manifest"].get(key)!=job["manifest"].get(key) for key in ("job_id","input_identity","standard_id","edition","source_sha256")):
  raise WorkflowError("quality_event_scope_mismatch","Sampling stage belongs to a different registered source.")
 plan=stage_result["plan"]
 return stage,plan

def _target_reference(path:Path,job:dict[str,Any])->dict[str,Any]:
 if path.name!="stage-manifest.json":
  raise WorkflowError("quality_event_scope_mismatch","Target must be a committed stage manifest.")
 if path.parent.parent.name=="workflow-stages":
  from workflow_contract import validate_workflow_stage
  stage=validate_workflow_stage(path,allow_controlled_test=True)
  record=stage["manifest"]
 else:
  from source_contract import validate_stage
  stage=validate_stage(path)
  record=stage["manifest"]
 identity_keys=("job_id","input_identity","source_sha256") if path.parent.parent.name=="source-stages" else ("job_id","input_identity","standard_id","edition","source_sha256")
 if any(record.get(key)!=job["manifest"].get(key) for key in identity_keys):
  raise WorkflowError("quality_event_scope_mismatch","Target stage belongs to a different registered source.")
 return record

def _validate_stage_kind_target(stage_kind:str,path:Path,record:dict[str,Any])->None:
 is_source=path.parent.parent.name=="source-stages"
 is_workflow=path.parent.parent.name=="workflow-stages"
 if stage_kind=="source":
  if not is_source or record.get("stage_type") not in {"source_text","source_ocr","source_review","source_advance"}:
   raise WorkflowError("quality_event_scope_mismatch","Source findings must bind a registered source-processing stage.")
 elif stage_kind in {"translation","requirements","semantic"}:
  if not is_workflow or record.get("stage_type") not in {"draft_articles","requirements_import","semantic_import","historical_import"}:
   raise WorkflowError("quality_event_scope_mismatch","Downstream findings must bind a registered workflow result stage.")

def _validate_event_references(event:dict[str,Any],job:dict[str,Any])->None:
 sample_path=resolve_local_path(event["sampling_stage_manifest_path"],require_exists=True)
 if is_link_or_reparse(sample_path): raise WorkflowError("control_chain_invalid","Sampling manifest cannot be a link.")
 sample,plan=_sampling_reference(sample_path,job)
 if (plan.get("stage_kind")!=event["stage_kind"] or plan.get("population_sha256")!=event["population_sha256"]
     or hash_file(sample["output_paths"]["sampling-plan.json"])!=event["sampling_plan_sha256"]
     or hash_file(sample_path)!=event["sampling_stage_sha256"] or event["item_id"] not in plan.get("union_ids",[])
     or event["sampling_input_kind"]!=plan.get("input_kind") or event["sampling_execution_kind"]!=plan.get("execution_kind")
     or event["sampling_evidence_kind"]!=plan.get("evidence_kind") or event["sampling_test_only"] is not plan.get("test_only")):
  raise WorkflowError("control_chain_invalid","Quality event does not bind an item in the declared sampling plan.")
 target_path=resolve_local_path(event["target_stage_manifest_path"],require_exists=True)
 if is_link_or_reparse(target_path): raise WorkflowError("control_chain_invalid","Target stage manifest cannot be a link.")
 bound={item["path"]:item["sha256"] for item in sample["manifest"]["inputs"]}
 if bound.get(str(target_path))!=hash_file(target_path): raise WorkflowError("control_chain_invalid","Target stage is not a hash-bound direct input to the sampling stage.")
 target_record=_target_reference(target_path,job)
 _validate_stage_kind_target(event["stage_kind"],target_path,target_record)
 if target_record.get("manifest_sha256")!=event["phase_revision"] or target_record.get("stage_type")!=event["target_stage_type"]:
  raise WorkflowError("control_chain_invalid","Quality event phase revision does not match the bound target stage.")
 evidence_path=resolve_local_path(event["evidence"]["path"],require_exists=True)
 if is_link_or_reparse(evidence_path) or not evidence_path.is_file() or hash_file(evidence_path)!=event["evidence"]["sha256"]:
  raise WorkflowError("control_chain_invalid","Quality event evidence bytes are missing or changed.")
 if event["evidence_kind"]=="actual" and (plan.get("test_only") or plan.get("input_kind")=="synthetic" or plan.get("execution_kind")!="actual_local" or plan.get("evidence_kind")!="actual"):
  raise WorkflowError("control_chain_invalid","Synthetic or controlled sampling cannot be relabeled as actual evidence.")


def _affected(event:dict[str,Any], consumer_stage:str)->bool:
 stage=event["stage_kind"]
 descendants={"source":{"source","translation","requirements","semantic","articles","sampling","source_sampling","translation_sampling","staging","vault","signoff"},
 "translation":{"translation","semantic","articles","sampling","translation_sampling","staging","vault","signoff"},
 "requirements":{"requirements","sampling","translation_sampling","staging","vault","signoff"},
 "semantic":{"semantic","sampling","translation_sampling","staging","vault","signoff"}}
 return consumer_stage in descendants.get(stage,{stage})

def resolve_quality_control(manifest_path:Path, *, stage_kind:str, purpose:str="integrity_only")->dict[str,Any]:
 """Return verified chain and stage-local pause epoch; ordinary consumers are rejected when paused."""
 if purpose not in {"diagnostic_recheck","resume_evaluate","integrity_only"}: raise WorkflowError("quality_purpose_invalid","Unknown fixed quality-control purpose.")
 if stage_kind not in STAGES: raise WorkflowError("quality_stage_invalid","Unknown quality consumer stage.")
 job=validate_workflow_job(manifest_path); events=_load_chain(job)
 pauses=[e for e in events if e["defect_type"] in SUBSTANTIVE and _affected(e,stage_kind)]
 epoch=_hash([e["event_sha256"] for e in pauses])
 return {"events":events,"paused":bool(pauses),"pause_events":pauses,"quality_epoch":epoch,"stage_kind":stage_kind,"purpose":purpose}

def assert_quality_consumable(manifest_path:Path, *, stage_kind:str)->str:
 """Enforce the ordinary-consumption gate and return the stage-local epoch."""
 state=resolve_quality_control(manifest_path,stage_kind=stage_kind,purpose="integrity_only")
 if state["paused"]: raise WorkflowError("quality_paused","Quality pause blocks this stage's ordinary consumption.")
 return state["quality_epoch"]

def _response(status:str,code:str,**extra:Any)->int:
 code_num={"complete":0,"blocked":2,"rejected":3,"conflict":4}[status]
 print(json.dumps({"status":status,"code":code,"output_files":extra.pop("output_files",[]),"next_steps":extra.pop("next_steps",[] if status=="complete" else ["Inspect the quality event chain and stage evidence before retrying."]),**extra},ensure_ascii=False,sort_keys=True)); return code_num

def _record(path:Path)->int:
 req=load_json(path)
 from workflow_contract import load_workflow_request
 req=load_workflow_request(path,"quality_control_record_request")
 job=validate_workflow_job(Path(req["manifest_path"]))
 if not _safe_event_id(req.get("event_id","")) or req.get("defect_type") not in SUBSTANTIVE|FORMATTING: raise WorkflowError("quality_event_invalid","Quality event has an invalid fixed field.")
 root=Path(job["job_dir"])/"control-events"; root.mkdir(exist_ok=True)
 root=resolve_local_path(str(root),require_exists=True)
 if is_link_or_reparse(root) or not root.is_dir(): raise WorkflowError("control_chain_invalid","Quality event directory is unsafe.")
 existing=_load_chain(job)
 payload={k:v for k,v in req.items() if k!="manifest_path"}
 for prior in existing:
  if prior["event_id"]==req["event_id"]:
   old={k:v for k,v in prior.items() if k not in {"sequence","previous_event_sha256","event_sha256","job_id","input_identity","standard_id","edition","source_sha256","sampling_stage_sha256","target_stage_type","sampling_input_kind","sampling_execution_kind","sampling_evidence_kind","sampling_test_only"}}
   return _response("complete","idempotent") if old==payload else _response("conflict","event_id_conflict")
 sample_path=resolve_local_path(req["sampling_stage_manifest_path"],require_exists=True)
 target_path=resolve_local_path(req["target_stage_manifest_path"],require_exists=True)
 if is_link_or_reparse(sample_path) or is_link_or_reparse(target_path): raise WorkflowError("quality_event_scope_mismatch","Stage manifests cannot be links or reparse points.")
 sample,plan=_sampling_reference(sample_path,job)
 target_record=_target_reference(target_path,job)
 _validate_stage_kind_target(req["stage_kind"],target_path,target_record)
 evidence_path=resolve_local_path(req["evidence"]["path"],require_exists=True)
 if plan.get("stage_kind")!=req["stage_kind"] or plan.get("population_sha256")!=req["population_sha256"] or hash_file(sample["output_paths"]["sampling-plan.json"])!=req["sampling_plan_sha256"] or req["item_id"] not in plan.get("union_ids",[]):
  raise WorkflowError("quality_event_scope_mismatch","Event stage, population, plan hash, or item ID does not match the committed sampling plan.")
 bound={item["path"]:item["sha256"] for item in sample["manifest"]["inputs"]}
 if bound.get(str(target_path))!=hash_file(target_path): raise WorkflowError("quality_event_scope_mismatch","The target stage is not a byte-hash-bound direct input to the sampling stage.")
 if req["phase_revision"]!=target_record.get("manifest_sha256"): raise WorkflowError("quality_event_scope_mismatch","The event phase revision does not equal the target stage manifest revision.")
 if is_link_or_reparse(evidence_path) or not evidence_path.is_file() or hash_file(evidence_path)!=req["evidence"]["sha256"]:
  raise WorkflowError("quality_event_evidence_invalid","Event evidence file is missing, unsafe, or changed.")
 if req["evidence_kind"]=="actual" and (plan.get("test_only") or plan.get("input_kind")=="synthetic" or plan.get("execution_kind")!="actual_local" or plan.get("evidence_kind")!="actual"):
  raise WorkflowError("quality_event_evidence_invalid","Synthetic or controlled sampling cannot be relabeled as actual evidence.")
 target=root/req["event_id"]
 lock=root/".write.lock"
 if is_link_or_reparse(lock): raise WorkflowError("control_chain_invalid","Quality writer lock cannot be a link or reparse point.")
 try: fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
 except FileExistsError: raise WorkflowError("control_lock_held","A quality-control writer lock exists; manual inspection is required.")
 os.close(fd)
 # Interrupted writes intentionally retain the lock for manual inspection.
 try:
  # Re-read after acquiring exclusive lock to avoid duplicate sequence assignment.
  existing=_load_chain({**job,"job_dir":Path(job["job_dir"])},allow_writer_lock=True)
  if target.exists(): raise WorkflowError("event_id_conflict","Quality event ID already exists.")
  manifest=job["manifest"]
  event={**payload,"sampling_stage_manifest_path":str(sample_path),"sampling_stage_sha256":hash_file(sample_path),"sampling_input_kind":plan["input_kind"],"sampling_execution_kind":plan["execution_kind"],"sampling_evidence_kind":plan["evidence_kind"],"sampling_test_only":plan["test_only"],"target_stage_manifest_path":str(target_path),"target_stage_type":target_record.get("stage_type"),"job_id":manifest["job_id"],"input_identity":manifest["input_identity"],"standard_id":manifest["standard_id"],"edition":manifest["edition"],"source_sha256":manifest["source_sha256"],"sequence":len(existing)+1,"previous_event_sha256":existing[-1]["event_sha256"] if existing else "0"*64}
  event["event_sha256"]=_hash(event)
  target.mkdir(exist_ok=False); (target/"event.json").write_bytes(canonical_json(event)); (target/"manifest.json").write_bytes(canonical_json({"schema_version":"1.0","event_id":req["event_id"],"event_sha256":hash_file(target/"event.json")}))
  lock.unlink()
 except Exception: raise
 return _response("complete","recorded",event_sha256=event["event_sha256"])

def _status(path:Path)->int:
 from workflow_contract import load_workflow_request
 req=load_workflow_request(path,"quality_control_status_request"); result=resolve_quality_control(Path(req["manifest_path"]),stage_kind=req["stage_kind"],purpose="integrity_only")
 return _response("complete","status",paused=result["paused"],stage_kind=result["stage_kind"],quality_epoch=result["quality_epoch"],events=result["events"],pause_event_ids=[e["event_id"] for e in result["pause_events"]])

def main(argv:list[str]|None=None)->int:
 configure_utf8_output(); parser=argparse.ArgumentParser(description=__doc__); subs=parser.add_subparsers(dest="command",required=True)
 for name in ("record","status"):
  sub=subs.add_parser(name); sub.add_argument("--request",required=True,type=Path)
 args=parser.parse_args(argv)
 try:
  path=resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd()/args.request),require_exists=True)
  return _record(path) if args.command=="record" else _status(path)
 except WorkflowError as e: return _response("conflict" if e.code=="event_id_conflict" else "blocked" if e.code in {"quality_paused","control_lock_held","control_chain_invalid"} else "rejected",e.code,message=str(e))
 except (ContractError,OSError,ValueError,KeyError,TypeError): return _response("rejected","request_or_filesystem_error")
if __name__=="__main__": raise SystemExit(main())
