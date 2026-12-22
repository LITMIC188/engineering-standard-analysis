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
def _current_rules_manifest(stage_kind:str)->dict[str,Any]:
 paths={"quality_control":Path(__file__).resolve(),"quality_recheck_model":Path(__file__).resolve().parent/"quality_recheck_model.py",
  "validate_translation":Path(__file__).resolve().parent/"validate_translation.py","source_contract":Path(__file__).resolve().parent/"source_contract.py",
  "source_advance":Path(__file__).resolve().parent/"source_advance.py"}
 if stage_kind=="translation": paths.update({"draft_articles":Path(__file__).resolve().parent/"draft_articles.py","workflow_task":Path(__file__).resolve().parent/"workflow_task.py"})
 else:
  schema_dir=Path(__file__).resolve().parent.parent/"schemas"
  paths.update({"source_text":Path(__file__).resolve().parent/"source_text.py","source_review":Path(__file__).resolve().parent/"source_review.py",
   "source_revision":Path(__file__).resolve().parent/"source_revision.py",
   "source_revision_corrections_schema":schema_dir/"source_revision_corrections.schema.json",
   "source_revision_import_request_schema":schema_dir/"source_revision_import_request.schema.json",
   "source_revision_validate_request_schema":schema_dir/"source_revision_validate_request.schema.json"})
 components=[{"name":name,"sha256":hash_file(path)} for name,path in sorted(paths.items())]
 return {"schema_version":"1.0","components":components,"aggregate_sha256":_hash(components)}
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
  resolution=event.get("event_kind")=="resolution"
  try: validate_workflow_document(event,"quality_control_resolution_event" if resolution else "quality_control_event")
  except Exception as error: raise WorkflowError("control_chain_invalid","Quality event schema is invalid.") from error
  identity=job["manifest"]
  if any(event.get(key)!=identity.get(key) for key in ("job_id","input_identity","standard_id","edition","source_sha256")):
   raise WorkflowError("control_chain_invalid","Quality event is bound to a different registration.")
  if not resolution:
   try: _validate_event_references(event,job)
   except WorkflowError as error: raise WorkflowError("control_chain_invalid",f"Quality event references failed integrity validation ({error.code}).") from error
   except (ContractError,OSError,ValueError,KeyError,TypeError) as error: raise WorkflowError("control_chain_invalid","Quality event references failed integrity validation (artifact or schema error).") from error
  if manifest!={"schema_version":"1.0","event_id":directory.name,"event_sha256":hash_file(event_path)} or event.get("event_id")!=directory.name or event.get("event_sha256")!=_hash({k:v for k,v in event.items() if k!="event_sha256"}):
   raise WorkflowError("control_chain_invalid","Quality event integrity check failed.")
  rows.append(event)
 rows.sort(key=lambda e:e.get("sequence",0))
 previous="0"*64
 prior_by_id:dict[str,dict[str,Any]]={}; latest_resolution_by_pause:dict[str,dict[str,Any]]={}
 for n,event in enumerate(rows,1):
  if isinstance(event.get("sequence"),bool) or event.get("sequence")!=n or event.get("previous_event_sha256")!=previous: raise WorkflowError("control_chain_invalid","Quality event chain contains a gap, duplicate, or fork.")
  if event.get("event_kind")=="resolution":
   refs=event["resolved_pause_refs"]
   if len({ref["event_id"] for ref in refs})!=len(refs): raise WorkflowError("control_chain_invalid","Resolution repeats a pause event reference.")
   for ref in refs:
    prior=prior_by_id.get(ref["event_id"])
    if not prior or prior.get("event_kind")=="resolution" or prior.get("event_sha256")!=ref["event_sha256"] or prior.get("stage_kind")!=event["stage_kind"]:
     raise WorkflowError("control_chain_invalid","Resolution does not uniquely bind an earlier active pause event.")
   from workflow_contract import validate_workflow_stage
   try:
    stage=validate_workflow_stage(Path(event["recheck_stage_manifest_path"]),expected_stage_type="quality_recheck",allow_controlled_test=True)
    if hash_file(Path(event["recheck_stage_manifest_path"]))!=event["recheck_stage_sha256"] or stage["manifest"].get("job_id")!=event["job_id"]:
     raise WorkflowError("control_chain_invalid","Resolution recheck stage hash or registration is stale.")
    rules_manifest_path=stage["output_paths"].get("rules-manifest.json")
    if rules_manifest_path is None: raise WorkflowError("control_chain_invalid","Resolution stage is missing its immutable rules manifest.")
    rules_manifest=load_json(rules_manifest_path)
    from workflow_contract import validate_workflow_document
    validate_workflow_document(rules_manifest,"quality_control_rules_manifest")
    component_names=[item.get("name") for item in rules_manifest["components"]]
    if component_names!=sorted(set(component_names)) or rules_manifest["aggregate_sha256"]!=_hash(rules_manifest["components"]):
     raise WorkflowError("control_chain_invalid","Immutable rules manifest component names or aggregate signature is invalid.")
    for ref in refs:
     prior_resolution=latest_resolution_by_pause.get(ref["event_id"])
     if prior_resolution is not None and prior_resolution.get("_rules_signature")==rules_manifest["aggregate_sha256"]:
      raise WorkflowError("control_chain_invalid","A pause cannot be resolved twice under the same immutable rules version.")
    current_rules=_current_rules_manifest(event["stage_kind"])
    stale_rules=rules_manifest!=current_rules
    recheck_request_role=next((item for item in stage["manifest"].get("inputs",[]) if isinstance(item,dict) and item.get("role")=="recheck_request"),None)
    if not recheck_request_role: raise WorkflowError("control_chain_invalid","Resolution recheck stage is missing its original bound request.")
    if not stale_rules:
     import contextlib,io
     with contextlib.redirect_stdout(io.StringIO()):
      _recheck(resolve_local_path(recheck_request_role["path"],require_exists=True),prior_events=rows[:n-1])
     stage=validate_workflow_stage(Path(event["recheck_stage_manifest_path"]),expected_stage_type="quality_recheck",allow_controlled_test=True)
     if hash_file(Path(event["recheck_stage_manifest_path"]))!=event["recheck_stage_sha256"]:
      raise WorkflowError("control_chain_invalid","Resolution recheck stage changed during deterministic reconstruction.")
    report=load_json(stage["output_paths"]["recheck-report.json"])
    review=load_json(stage["output_paths"]["required-human-review.json"])
    validate_workflow_document(report,"quality_control_recheck_report")
    validate_workflow_document(review,"quality_control_required_human_review")
    event["_stale_resolution"]=stale_rules
    event["_rules_signature"]=rules_manifest["aggregate_sha256"]
    reviewer_events=event["reviewer_events"]
    required_ids=review.get("required_item_ids",[])
    required_categories={item.get("item_id"):item.get("required_categories") for item in review.get("required_categories_by_item",[]) if isinstance(item,dict)}
    review_by_id={item.get("item_id"):item for item in reviewer_events}
    report_hash=hash_file(stage["output_paths"]["recheck-report.json"])
    revision_hashes={item["item_id"]:item["sha256"] for item in event["accepted_revision"]["item_content_sha256"]}
    reviews_valid=(len(review_by_id)==len(reviewer_events) and set(review_by_id)==set(required_ids)
      and all(item.get("verdict")=="accepted" and item.get("recheck_report_sha256")==report_hash
        and item.get("revision_content_sha256")==revision_hashes.get(item.get("item_id"))
        and sorted(item.get("review_categories",[]) or [])==sorted(required_categories.get(item.get("item_id")) or []) for item in reviewer_events))
    unresolved_reviewable=all(item.get("status")=="clear" or (item.get("status")=="unresolved" and item.get("checks") and all(check.get("finding_ids")==["source_text_unavailable"] for check in item["checks"])) for item in report.get("items",[]))
    if report.get("resolution_eligible") is not True or report.get("status")!="awaiting_human_review" or report.get("accepted_revision")!=event["accepted_revision"] or not unresolved_reviewable or not reviews_valid:
     raise WorkflowError("control_chain_invalid","Resolution stage does not contain complete clear checks and item-level human review.")
    accepted=event["accepted_revision"]
    if accepted.get("kind")=="source_candidate":
     from source_contract import validate_stage
     accepted_stage=validate_stage(Path(accepted["manifest_path"]))
     accepted_type=accepted_stage["manifest"].get("stage_type")
     if accepted_type=="source_revision":
      from source_revision import load_revision_stage
      accepted_stage=load_revision_stage(Path(accepted["manifest_path"]),allow_controlled_test=True)
      revision_report=load_json(accepted_stage["output_paths"]["revision-report.json"])
      pause_targets={resolve_local_path(prior["target_stage_manifest_path"],require_exists=True)
        for ref in refs if (prior:=prior_by_id.get(ref["event_id"])) is not None}
      if (len(pause_targets)!=1 or revision_report.get("base_stage_manifest_path")!=str(next(iter(pause_targets)))
          or revision_report.get("base_stage_manifest_sha256")!=hash_file(next(iter(pause_targets)))):
       raise WorkflowError("control_chain_invalid","Accepted source revision is not based on the exact resolved pause target.")
     candidate_path=accepted_stage["output_paths"].get("candidates.json")
     if (accepted_type not in {"source_text","source_ocr","source_revision"} or
         hash_file(Path(accepted["manifest_path"]))!=accepted["manifest_sha256"] or not candidate_path or
         hash_file(candidate_path)!=accepted["candidates_sha256"] or accepted_stage["manifest"].get("source_sha256")!=event["source_sha256"]):
      raise WorkflowError("control_chain_invalid","Accepted source revision no longer validates against its original typed PDF identity.")
     candidate=load_json(candidate_path); by_id={block.get("block_id"):block for block in candidate.get("blocks",[]) if isinstance(block,dict)}; content=[]
     for page in candidate.get("pages",[]):
      ids=page.get("block_ids",[]); texts=[]
      if not ids: raise WorkflowError("control_chain_invalid","Accepted source revision page mapping is incomplete.")
      for block_id in ids:
       row=by_id.get(block_id)
       if row is None: raise WorkflowError("control_chain_invalid","Accepted source revision page mapping is incomplete.")
       texts.append(row["original_text"])
      content.append({"item_id":f"page:{page['pdf_page']}","sha256":_hash({"block_ids":ids,"texts":texts})})
     content.extend({"item_id":f"block:{block['block_id']}","sha256":hashlib.sha256(block["original_text"].encode("utf-8")).hexdigest()} for block in candidate.get("blocks",[]))
     if _hash(content)!=accepted["content_sha256"] or candidate.get("input_kind")!=accepted["input_kind"] or candidate.get("producer",{}).get("execution_kind")!=accepted["execution_kind"]:
      raise WorkflowError("control_chain_invalid","Accepted source revision content or evidence lineage changed.")
    elif accepted.get("kind")=="translation_candidate":
     revision_path=resolve_local_path(accepted["path"],require_exists=True)
     if hash_file(revision_path)!=accepted["sha256"]:
      raise WorkflowError("control_chain_invalid","Accepted translation revision content changed after resolution.")
     from workflow_contract import load_workflow_request
     revision=load_workflow_request(revision_path,"quality_control_translation_revision")
     content=[{"item_id":"block:"+item["block_id"],"sha256":item["translation_sha256"]} for item in revision["blocks"]]
     evidence=resolve_local_path(revision["evidence"]["path"],require_exists=True)
     if (_hash(content)!=accepted["content_sha256"] or content!=accepted["item_content_sha256"] or
         is_link_or_reparse(evidence) or not evidence.is_file() or hash_file(evidence)!=revision["evidence"]["sha256"]):
      raise WorkflowError("control_chain_invalid","Accepted translation revision content or evidence failed recomputation.")
    for reviewer_event in reviewer_events:
     evidence=resolve_local_path(reviewer_event["evidence"]["path"],require_exists=True)
     if is_link_or_reparse(evidence) or not evidence.is_file() or hash_file(evidence)!=reviewer_event["evidence"]["sha256"]:
      raise WorkflowError("control_chain_invalid","Resolution reviewer evidence is missing or changed.")
   except (WorkflowError,ContractError,OSError,ValueError,KeyError,TypeError) as error:
    raise WorkflowError("control_chain_invalid","Resolution stage failed integrity or completion validation.") from error
   for ref in refs: latest_resolution_by_pause[ref["event_id"]]=event
  else:
   prior_by_id[event["event_id"]]=event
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
  if not is_source or record.get("stage_type") not in {"source_text","source_ocr","source_revision","source_review","source_advance"}:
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

def _requires_controlled_authorization(job:dict[str,Any],pause_events:list[dict[str,Any]])->bool:
 if job["manifest"].get("input_kind")=="synthetic": return True
 return any(event.get("sampling_test_only") is True or event.get("sampling_input_kind")=="synthetic" or
  event.get("sampling_execution_kind")=="controlled_test" or event.get("sampling_evidence_kind")=="test_only" or
  event.get("evidence_kind")=="test_only" for event in pause_events)

def _state_for_history(events:list[dict[str,Any]], *, stage_kind:str)->dict[str,Any]:
 if stage_kind not in STAGES: raise WorkflowError("quality_stage_invalid","Unknown quality consumer stage.")
 latest_resolution_by_pause={ref["event_id"]:event for event in events if event.get("event_kind")=="resolution" for ref in event["resolved_pause_refs"]}
 pauses=[e for e in events if e.get("event_kind")!="resolution" and e["defect_type"] in SUBSTANTIVE and _affected(e,stage_kind)
  and (latest_resolution_by_pause.get(e["event_id"]) is None or latest_resolution_by_pause[e["event_id"]].get("_stale_resolution"))]
 history=[e for e in events if e.get("event_kind")=="resolution" and _affected(e,stage_kind) or e.get("event_kind")!="resolution" and e["defect_type"] in SUBSTANTIVE and _affected(e,stage_kind)]
 epoch=_hash({"rules_sha256":_current_rules_manifest(stage_kind)["aggregate_sha256"],"history":[{"event_sha256":e["event_sha256"],"effective":not e.get("_stale_resolution",False)} for e in history]})
 return {"events":events,"paused":bool(pauses),"pause_events":pauses,"quality_epoch":epoch,"stage_kind":stage_kind}

def resolve_quality_control(manifest_path:Path, *, stage_kind:str, purpose:str="integrity_only")->dict[str,Any]:
 """Return verified chain and stage-local pause epoch; ordinary consumers are rejected when paused."""
 if purpose not in {"diagnostic_recheck","resume_evaluate","integrity_only"}: raise WorkflowError("quality_purpose_invalid","Unknown fixed quality-control purpose.")
 if stage_kind not in STAGES: raise WorkflowError("quality_stage_invalid","Unknown quality consumer stage.")
 job=validate_workflow_job(manifest_path); events=_load_chain(job)
 result=_state_for_history(events,stage_kind=stage_kind); result["purpose"]=purpose
 return result

def assert_quality_consumable(manifest_path:Path, *, stage_kind:str)->str:
 """Enforce the ordinary-consumption gate and return the stage-local epoch."""
 state=resolve_quality_control(manifest_path,stage_kind=stage_kind,purpose="integrity_only")
 if state["paused"]: raise WorkflowError("quality_paused","Quality pause blocks this stage's ordinary consumption.")
 return state["quality_epoch"]

def assert_accepted_translation(manifest_path:Path, *, block_id:str, translation:str)->None:
 """Require ordinary imports after resume to carry the latest reviewed block text."""
 state=resolve_quality_control(manifest_path,stage_kind="translation",purpose="integrity_only")
 resolutions=[event for event in state["events"] if event.get("event_kind")=="resolution" and not event.get("_stale_resolution") and _affected(event,"translation")]
 translation_resolution=next(((index,event) for index,event in reversed(list(enumerate(state["events"])))
                              if event.get("event_kind")=="resolution" and not event.get("_stale_resolution") and event["accepted_revision"].get("kind")=="translation_candidate"),None)
 source_resolution=next(((index,event) for index,event in reversed(list(enumerate(state["events"])))
                         if event.get("event_kind")=="resolution" and not event.get("_stale_resolution") and event["accepted_revision"].get("kind")=="source_candidate"),None)
 accepted=translation_resolution[1]["accepted_revision"] if translation_resolution else None
 if accepted is None: return
 if source_resolution and (translation_resolution is None or source_resolution[0]>translation_resolution[0]
                           or accepted.get("source_basis_manifest_sha256")!=source_resolution[1]["accepted_revision"]["manifest_sha256"]):
  accepted=None
 if accepted is None: return
 expected={item["item_id"]:item["sha256"] for item in accepted["item_content_sha256"]}.get("block:"+block_id)
 actual=hashlib.sha256(translation.encode("utf-8")).hexdigest()
 if expected is None or actual!=expected:
  raise WorkflowError("accepted_revision_mismatch","Imported translation text must match the reviewed post-resume candidate for this source block.")

def assert_accepted_source_candidate(manifest_path:Path,candidate_manifest_path:Path)->None:
 """Require source advancement after resume to use the exact reviewed typed candidate."""
 from source_contract import validate_stage
 stage=validate_stage(candidate_manifest_path)
 candidate=load_json(stage["output_paths"]["candidates.json"])
 job=validate_workflow_job(manifest_path)
 state=resolve_quality_control(job["manifest_path"],stage_kind="source",purpose="integrity_only")
 resolutions=[event for event in state["events"] if event.get("event_kind")=="resolution" and not event.get("_stale_resolution") and event["accepted_revision"].get("kind")=="source_candidate"]
 if not resolutions: return
 accepted=resolutions[-1]["accepted_revision"]
 content=[]
 by_id={block["block_id"]:block for block in candidate.get("blocks",[])}
 for page in candidate.get("pages",[]):
  ids=page.get("block_ids",[]); rows=[by_id.get(block_id) for block_id in ids]
  if not ids or any(row is None for row in rows): raise WorkflowError("accepted_revision_mismatch","Source candidate page mapping is incomplete.")
  content.append({"item_id":f"page:{page['pdf_page']}","sha256":_hash({"block_ids":ids,"texts":[row["original_text"] for row in rows if row is not None]})})
 content.extend({"item_id":f"block:{block['block_id']}","sha256":hashlib.sha256(block["original_text"].encode("utf-8")).hexdigest()} for block in candidate.get("blocks",[]))
 if (str(candidate_manifest_path.resolve())!=accepted["manifest_path"] or hash_file(candidate_manifest_path)!=accepted["manifest_sha256"]
     or hash_file(stage["output_paths"]["candidates.json"])!=accepted["candidates_sha256"] or _hash(content)!=accepted["content_sha256"]):
  raise WorkflowError("accepted_revision_mismatch","Source advance must use the exact reviewed post-resume candidate and page/block content.")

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
 return _response("complete","status",paused=result["paused"],stage_kind=result["stage_kind"],quality_epoch=result["quality_epoch"],events=result["events"],pause_event_ids=[e["event_id"] for e in result["pause_events"]],stale_resolutions=[e["event_id"] for e in result["events"] if e.get("_stale_resolution")])

def _recheck(path:Path, *, prior_events:list[dict[str,Any]]|None=None)->int:
 from workflow_contract import (build_workflow_stage_record, commit_workflow_stage,
                                load_workflow_request, resolve_workflow_stage_directory)
 from workflow_contract import validate_workflow_document
 req=load_workflow_request(path,"quality_control_recheck_request")
 job=validate_workflow_job(Path(req["manifest_path"]))
 importing_model=bool(req.get("model_task_stage_manifest_path") or req.get("model_result_path"))
 if importing_model and (not req.get("model_task_stage_manifest_path") or not req.get("model_result_path") or req.get("model_task_id") or req.get("expected_model_producer")):
  raise WorkflowError("invalid_model_import_request","A model recheck either exports a new task or imports one prior task/result pair.")
 state=_state_for_history(prior_events,stage_kind=req["stage_kind"]) if prior_events is not None else resolve_quality_control(job["manifest_path"],stage_kind=req["stage_kind"],purpose="diagnostic_recheck")
 active={event["event_id"]:event for event in state["pause_events"]}
 if set(req["pause_event_ids"])!=set(active):
  raise WorkflowError("recheck_pause_scope_mismatch","Recheck must explicitly bind every currently active pause affecting this phase.")
 if not state["paused"]:
  raise WorkflowError("recheck_not_paused","A quality recheck requires an active substantive pause.")
 if not req["allow_controlled_test"] and _requires_controlled_authorization(job,list(active.values())):
  raise WorkflowError("controlled_test_forbidden","Current authorization does not permit rechecking this controlled or synthetic quality lineage.")

 plans=[]; input_paths={"job_registration":job["manifest_path"],"registered_source_pdf":Path(job["manifest"]["source_pdf"]),"recheck_request":path}
 rules_manifest=_current_rules_manifest(req["stage_kind"])
 for event_id in req["pause_event_ids"]:
  event=active[event_id]
  sample_path=resolve_local_path(event["sampling_stage_manifest_path"],require_exists=True)
  sample,plan=_sampling_reference(sample_path,job)
  if plan.get("population_sha256")!=event["population_sha256"] or plan.get("stage_kind")!=req["stage_kind"]:
   raise WorkflowError("recheck_population_mismatch","Pause event no longer matches the committed sampling population.")
  plans.append((event,plan))
  event_path=Path(job["job_dir"])/"control-events"/event_id/"event.json"
  input_paths[f"pause_event_{event_id}"]=event_path
  input_paths[f"sampling_stage_{event_id}"]=sample_path
  input_paths[f"sampling_plan_{event_id}"]=sample["output_paths"]["sampling-plan.json"]
  input_paths[f"target_stage_{event_id}"]=resolve_local_path(event["target_stage_manifest_path"],require_exists=True)
  input_paths[f"finding_evidence_{event_id}"]=resolve_local_path(event["evidence"]["path"],require_exists=True)
 population_rows=plans[0][1].get("population")
 population_ids=[row.get("item_id") for row in population_rows] if isinstance(population_rows,list) else None
 population_sha256=plans[0][1].get("population_sha256")
 if not isinstance(population_ids,list) or not population_ids or any(
     [row.get("item_id") for row in plan.get("population",[])]!=population_ids or plan.get("population_sha256")!=population_sha256
     for _,plan in plans[1:]):
  raise WorkflowError("recheck_population_mismatch","All referenced pauses must bind the same complete phase population.")
 if len(set(population_ids))!=len(population_ids) or not all(isinstance(item,str) and item for item in population_ids):
  raise WorkflowError("recheck_population_invalid","The complete sampling population is invalid or duplicated.")

 translation_context=None; revision_doc=None; revision_path=None; revision_by_item={}; source_revision=None; source_candidate_stage=None; translation_source_basis=None
 if req.get("revision_candidate_path"):
  revision_path=resolve_local_path(req["revision_candidate_path"],require_exists=True)
  registration=job["manifest"]
  if req["stage_kind"]=="source":
   from source_contract import validate_stage
   source_candidate_stage=validate_stage(revision_path)
   candidate_stage_type=source_candidate_stage["manifest"].get("stage_type")
   if candidate_stage_type not in {"source_text","source_ocr","source_revision"}:
    raise WorkflowError("revision_candidate_invalid","Source revision must be a committed source_text, source_ocr, or source_revision candidate stage.")
   revision_report=None
   if candidate_stage_type=="source_revision":
    from source_revision import load_revision_stage
    source_candidate_stage=load_revision_stage(revision_path,allow_controlled_test=req["allow_controlled_test"])
    revision_report=load_json(source_candidate_stage["output_paths"]["revision-report.json"])
    if revision_report is None: raise WorkflowError("revision_candidate_invalid","Source revision report is missing.")
   revision_doc=load_json(source_candidate_stage["output_paths"]["candidates.json"])
   assert revision_doc is not None
   if any(revision_doc.get(key)!=registration.get(key) for key in ("job_id","input_identity","standard_id","edition")) or revision_doc.get("source",{}).get("sha256")!=registration.get("source_sha256"):
    raise WorkflowError("revision_identity_mismatch","Source revision belongs to a different registered job, edition, or PDF.")
   page_count=registration.get("physical_pages"); pages=revision_doc.get("pages",[]); blocks=revision_doc.get("blocks",[])
   revision_document=revision_doc
   if revision_document is None: raise WorkflowError("revision_candidate_invalid","Source revision candidate document is missing.")
   if len(pages)!=page_count or [item.get("pdf_page") for item in pages]!=list(range(1,page_count+1)):
    raise WorkflowError("revision_scope_mismatch","Source revision must cover every registered physical page in order.")
   block_by_id={item.get("block_id"):item for item in blocks}
   if not blocks or len(block_by_id)!=len(blocks) or any(not item.get("original_text","").strip() or item.get("source",{}).get("sha256")!=registration["source_sha256"] for item in blocks):
    raise WorkflowError("revision_scope_mismatch","Source revision requires unique, non-empty typed blocks bound to the registered PDF.")
   if candidate_stage_type=="source_revision":
    pause_targets={resolve_local_path(active[event_id]["target_stage_manifest_path"],require_exists=True) for event_id in req["pause_event_ids"]}
    if len(pause_targets)!=1:
     raise WorkflowError("revision_scope_mismatch","A source revision can resolve pauses bound to one exact target stage.")
    original_target=next(iter(pause_targets))
   else:
    original_target=resolve_local_path(active[req["pause_event_ids"][0]]["target_stage_manifest_path"],require_exists=True)
   original_stage=validate_stage(original_target)
   original_doc=load_json(original_stage["output_paths"]["candidates.json"])
   old_pages=[(page.get("pdf_page"),page.get("block_ids")) for page in original_doc.get("pages",[])]
   new_pages=[(page.get("pdf_page"),page.get("block_ids")) for page in pages]
   old_blocks={item.get("block_id"):item.get("source",{}).get("pdf_page") for item in original_doc.get("blocks",[])}
   new_blocks={item.get("block_id"):item.get("source",{}).get("pdf_page") for item in blocks}
   if candidate_stage_type=="source_revision":
    revision_report_document=revision_report
    if revision_report_document is None: raise WorkflowError("revision_candidate_invalid","Source revision report is missing.")
    if (revision_report_document.get("base_stage_manifest_path")!=str(original_target)
        or revision_report_document.get("base_stage_manifest_sha256")!=hash_file(original_target)):
     raise WorkflowError("revision_scope_mismatch","Source revision must descend from the exact currently paused target stage.")
    old_by_id={item.get("block_id"):item for item in original_doc.get("blocks",[])}
    new_by_id={item.get("block_id"):item for item in blocks}
    retained={item.get("block_id") for item in revision_report_document.get("retained_blocks",[]) if isinstance(item,dict)}
    old_to_new_rows=revision_report_document.get("old_to_new_blocks",[])
    correction_rows=revision_report_document.get("corrections",[])
    old_to_new={item.get("old_block_id"):item.get("new_block_ids") for item in old_to_new_rows if isinstance(item,dict)}
    correction_by_new={item.get("new_block_id"):item for item in correction_rows if isinstance(item,dict)}
    page_meta=lambda rows:[{key:value for key,value in page.items() if key not in {"block_ids"}} for page in rows]
    valid_lineage=(page_meta(original_doc.get("pages",[]))==page_meta(pages)
      and original_doc.get("source")==revision_document.get("source")
      and len(old_to_new)==len(old_to_new_rows) and len(correction_by_new)==len(correction_rows)
      and set(old_by_id)==retained.union(old_to_new)
      and all(block_id in new_by_id and {key:value for key,value in new_by_id[block_id].items() if key!="read_order"}==
        {key:value for key,value in old_by_id[block_id].items() if key!="read_order"} for block_id in retained)
      and all(isinstance(new_ids,list) and new_ids and
        (new_ids==[old_id] if old_id in retained else all(new_id in correction_by_new for new_id in new_ids))
        for old_id,new_ids in old_to_new.items())
      and all(isinstance(correction.get("old_block_ids"),list)
        and (not correction["old_block_ids"] or all(old_id in old_by_id and new_id in (old_to_new.get(old_id) or [])
          for old_id in correction["old_block_ids"]))
        and new_id not in old_by_id for new_id,correction in correction_by_new.items())
      and set(new_by_id)==retained.union(correction_by_new)
      and all(new_blocks.get(block_id)==old_blocks.get(block_id) for block_id in retained)
      and len(set(block.get("block_id") for block in blocks))==len(blocks))
    if not valid_lineage:
     raise WorkflowError("revision_scope_mismatch","Source revision lineage does not preserve every page and unchanged block or prove each correction mapping.")
   elif old_pages!=new_pages or old_blocks!=new_blocks:
    raise WorkflowError("revision_scope_mismatch","Source revision must preserve the original complete page and block mapping.")
   if population_ids!=[f"page:{page}" for page in range(1,page_count+1)]:
    raise WorkflowError("revision_population_mismatch","Source revision pause scope must cover every registered physical page.")
   revision_content=[]
   for page in pages:
    ids=page.get("block_ids",[]); page_blocks=[block_by_id.get(block_id) for block_id in ids]
    if not ids or any(block is None or block.get("source",{}).get("pdf_page")!=page["pdf_page"] for block in page_blocks):
     raise WorkflowError("revision_scope_mismatch","Source revision page-to-block mapping is incomplete or changed.")
    revision_content.append({"item_id":f"page:{page['pdf_page']}","sha256":_hash({"block_ids":ids,"texts":[block["original_text"] for block in page_blocks if block is not None]})})
   revision_content.extend({"item_id":f"block:{block['block_id']}","sha256":hashlib.sha256(block["original_text"].encode("utf-8")).hexdigest()} for block in blocks)
   source_revision={"kind":"source_candidate","manifest_path":str(revision_path),"manifest_sha256":hash_file(revision_path),
     "candidates_sha256":hash_file(source_candidate_stage["output_paths"]["candidates.json"]),"content_sha256":_hash(revision_content),
    "item_content_sha256":revision_content,"input_kind":revision_doc["input_kind"],"execution_kind":revision_doc["producer"]["execution_kind"],
    "evidence_kind":"test_only" if revision_doc["input_kind"]=="synthetic" or revision_doc["producer"]["execution_kind"]=="controlled_test" else "actual",
    "test_only":revision_doc["input_kind"]=="synthetic" or revision_doc["producer"]["execution_kind"]=="controlled_test"}
   if req["allow_controlled_test"] and source_revision["evidence_kind"]!="test_only":
    raise WorkflowError("revision_evidence_invalid","Controlled source revision request cannot be represented as actual evidence.")
   input_paths["revision_candidate_manifest"]=revision_path; input_paths["revision_candidates"]=source_candidate_stage["output_paths"]["candidates.json"]
   candidate_blocks=block_by_id
  else:
   from workflow_contract import load_workflow_request
   revision_doc=load_workflow_request(revision_path,"quality_control_translation_revision")
   assert revision_doc is not None
   if any(revision_doc.get(key)!=registration.get(key) for key in ("job_id","input_identity","standard_id","edition","source_sha256")):
    raise WorkflowError("revision_identity_mismatch","Translation revision belongs to a different registered job, edition, or source.")
   if revision_doc["evidence_kind"]=="actual" and (revision_doc["input_kind"]!="user_provided" or revision_doc["execution_kind"]!="actual_local" or revision_doc["test_only"] or req["allow_controlled_test"]):
    raise WorkflowError("revision_evidence_invalid","Synthetic or controlled revision evidence cannot be relabeled actual.")
   if revision_doc["test_only"] and revision_doc["evidence_kind"]!="test_only":
    raise WorkflowError("revision_evidence_invalid","Test-only revision lineage must remain test-only.")
   revision_evidence=resolve_local_path(revision_doc["evidence"]["path"],require_exists=True)
   if is_link_or_reparse(revision_evidence) or not revision_evidence.is_file() or hash_file(revision_evidence)!=revision_doc["evidence"]["sha256"]:
    raise WorkflowError("revision_evidence_invalid","Revision evidence is missing, unsafe, or changed.")
   article_paths={resolve_local_path(event["target_stage_manifest_path"],require_exists=True) for event,_ in plans}
   if len(article_paths)!=1: raise WorkflowError("revision_scope_mismatch","All translation pauses must share one current article/source scope.")
   article_path=next(iter(article_paths)); article_manifest=load_json(article_path)
   candidate_role=next((item for item in article_manifest.get("inputs",[]) if isinstance(item,dict) and item.get("role")=="candidate_stage_manifest"),None)
   if not candidate_role: raise WorkflowError("revision_scope_mismatch","Translation revision must bind its current typed source candidate.")
   translation_source_basis=hash_file(resolve_local_path(candidate_role["path"],require_exists=True))
   from draft_articles import load_articles_stage
   translation_context=load_articles_stage(article_path,allow_controlled_test=req["allow_controlled_test"],quality_purpose="diagnostic_recheck")
   if ["block:"+block["block_id"] for block in translation_context["blocks"]]!=population_ids:
    raise WorkflowError("revision_scope_mismatch","Translation revision must cover the exact full current block population in order.")
   by_block={block["block_id"]:block for block in translation_context["blocks"]}
   for item in revision_doc["blocks"]:
    block=by_block.get(item["block_id"]); expected_source=_hash({"block_id":item["block_id"],"original_text":block["original_text"],"source":block["source"]}) if block else None
    if expected_source!=item["source_block_sha256"] or hashlib.sha256(item["translation"].encode("utf-8")).hexdigest()!=item["translation_sha256"]:
     raise WorkflowError("revision_scope_mismatch","Revised translation text is not bound to its exact source block and content hash.")
    revision_by_item["block:"+item["block_id"]]=item
   if list(revision_by_item)!=population_ids: raise WorkflowError("revision_scope_mismatch","Translation revision must contain every full-population block exactly once and in order.")
   old_hashes={block_id:hashlib.sha256(value["translation"].encode("utf-8")).hexdigest() for block_id,value in translation_context["translations"].items()}
   if not any(old_hashes.get(item["block_id"])!=item["translation_sha256"] for item in revision_doc["blocks"]): raise WorkflowError("revision_unchanged","Revision candidate cannot reuse every known original translation unchanged.")
   input_paths["revision_candidate"]=revision_path; input_paths["revision_evidence"]=revision_evidence

 item_checks:dict[str,list[dict[str,Any]]]={item:[] for item in population_ids}
 for event,plan in plans:
  category=event["defect_type"]
  supported={"number":{"numbers","comparisons","formulas","equations"},"unit":{"units"}}
  applicable=supported.get(category)
  findings_by_item:dict[str,list[str]]={}
  ran=False
  if req["stage_kind"]=="source" and applicable:
   if source_candidate_stage is not None:
    assert revision_path is not None
    target_path=revision_path
   else: target_path=resolve_local_path(event["target_stage_manifest_path"],require_exists=True)
   target=load_json(target_path)
   if target.get("stage_type") in {"source_text","source_ocr","source_revision"}:
    try:
     from pypdf import PdfReader
     from source_contract import validate_stage
     from validate_translation import digits,unit_tokens
     validated=validate_stage(target_path)
     candidate=load_json(source_candidate_stage["output_paths"]["candidates.json"]) if source_candidate_stage is not None else load_json(validated["output_paths"]["candidates.json"])
     source_pdf=resolve_local_path(str(job["manifest"]["source_pdf"]),require_exists=True)
     if hash_file(source_pdf)!=job["manifest"]["source_sha256"] or candidate.get("source",{}).get("sha256")!=job["manifest"]["source_sha256"]:
      raise WorkflowError("recheck_source_mismatch","Source candidate or registered PDF differs from the original source identity.")
     reader=PdfReader(str(source_pdf),strict=True)
     if reader.is_encrypted or len(reader.pages)!=job["manifest"]["physical_pages"]:
      raise WorkflowError("recheck_source_mismatch","Registered PDF page count or readability changed.")
     page_text={f"page:{number}":page.extract_text() or "" for number,page in enumerate(reader.pages,1)}
     candidate_pages={page.get("pdf_page"):page for page in candidate.get("pages",[]) if isinstance(page,dict)}
     candidate_blocks={block.get("block_id"):block for block in candidate.get("blocks",[]) if isinstance(block,dict)}
     if set(population_ids)!={f"page:{number}" for number in range(1,len(reader.pages)+1)}:
      raise WorkflowError("recheck_population_mismatch","Source sample population does not cover every registered physical page.")
     for item_id in population_ids:
      number=int(item_id.split(":",1)[1]); page=candidate_pages.get(number)
      text="\n".join(candidate_blocks[block_id]["original_text"] for block_id in page.get("block_ids",[])
                       if block_id in candidate_blocks) if page else ""
      original=page_text.get(item_id,"")
      if not original.strip() or not text.strip():
       findings_by_item[item_id]=["source_text_unavailable"]
      else:
       findings=[]
       if "numbers" in applicable and digits(original)!=digits(text): findings.append("numbers")
       if "units" in applicable and unit_tokens(original)!=unit_tokens(text): findings.append("units")
       findings_by_item[item_id]=findings
     ran=True
    except WorkflowError:
     raise
    except Exception as error:
     raise WorkflowError("recheck_rule_failed","Same-class source token rule could not validate the complete registered PDF.") from error
  if req["stage_kind"]=="translation" and applicable:
   target_path=resolve_local_path(event["target_stage_manifest_path"],require_exists=True)
   if target_path.parent.parent.name=="workflow-stages" and load_json(target_path).get("stage_type")=="draft_articles":
    try:
     from draft_articles import _token_check, load_articles_stage
     loaded=translation_context or load_articles_stage(target_path,allow_controlled_test=req["allow_controlled_test"],quality_purpose="diagnostic_recheck")
     current_ids=["block:"+block["block_id"] for block in loaded["blocks"]]
     if current_ids!=population_ids:
      raise WorkflowError("recheck_population_mismatch","Translation article blocks differ from the full committed sample population.")
     for block in loaded["blocks"]:
      item_id="block:"+block["block_id"]
      translation=loaded["translations"].get(block["block_id"])
      revised=revision_by_item.get(item_id)
      if revised is not None:
       findings_by_item[item_id]=[finding["kind"] for finding in _token_check(block,revised["translation"])
                                  if finding["kind"] in applicable]
      elif translation is None:
       findings_by_item[item_id]=["missing_translation"]
      else:
       findings_by_item[item_id]=[finding["kind"] for finding in _token_check(block,translation["translation"])
                                  if finding["kind"] in applicable]
     ran=True
    except WorkflowError:
     raise
    except Exception as error:
     raise WorkflowError("recheck_rule_failed","Same-class translation rule could not validate the complete typed article stage.") from error
  rule_name="numbers" if category=="number" else "units" if category=="unit" else category
  for item_id in population_ids:
   if ran and findings_by_item.get(item_id)==["source_text_unavailable"]:
    item_checks[item_id].append({"rule":rule_name,"status":"unresolved","finding_ids":["source_text_unavailable"]})
   elif ran:
    finding_ids=sorted(set(findings_by_item.get(item_id,[])))
    item_checks[item_id].append({"rule":rule_name,"status":"defect" if finding_ids else "clear","finding_ids":finding_ids})
   else:
    item_checks[item_id].append({"rule":rule_name,"status":"unresolved","finding_ids":[]})

 # Unsupported classes remain explicitly unresolved: hashes and an inventory
 # are not evidence that semantic or source-level rules ran.
 item_statuses=[check["status"] for item in population_ids for check in item_checks[item]]
 has_defects="defect" in item_statuses
 has_unresolved="unresolved" in item_statuses
 resolution_eligible=not has_defects and not has_unresolved
 rules_signature=rules_manifest["aggregate_sha256"]
 model_categories=set()
 for event,_ in plans:
  defect=event["defect_type"]
  if defect=="unknown": model_categories.update({"number","unit","obligation","negation","condition","exception","source","reference"})
  elif defect not in {"number","unit"}: model_categories.add(defect)
 if req["stage_kind"]=="source":
  for checks in item_checks.values():
   for check in checks:
    if check.get("status")=="unresolved" and "source_text_unavailable" in check.get("finding_ids",[]):
     if check.get("rule")=="numbers": model_categories.add("number")
     elif check.get("rule")=="units": model_categories.add("unit")
 model_task=None
 model_result=None; model_report=None; prior_model_stage_path=None; prior_model_task=None; prior_export_request=None
 if importing_model:
  from workflow_contract import validate_workflow_stage
  prior_model_stage_path=resolve_local_path(req["model_task_stage_manifest_path"],require_exists=True)
  prior_model_stage=validate_workflow_stage(prior_model_stage_path,expected_stage_type="quality_recheck",allow_controlled_test=req["allow_controlled_test"])
  prior_model_task_path=prior_model_stage["output_paths"].get("recheck-model-task.json")
  if prior_model_task_path is None: raise WorkflowError("model_task_stage_invalid","Prior stage does not contain a committed model recheck task.")
  prior_model_task=load_json(prior_model_task_path)
  prior_request_role=next((item for item in prior_model_stage["manifest"].get("inputs",[]) if isinstance(item,dict) and item.get("role")=="recheck_request"),None)
  if prior_request_role is None: raise WorkflowError("model_task_stage_invalid","Prior model task stage is missing its original bound export request.")
  from workflow_contract import load_workflow_request
  prior_export_request=load_workflow_request(resolve_local_path(prior_request_role["path"],require_exists=True),"quality_control_recheck_request")
  if (_hash({key:value for key,value in prior_export_request.items() if key!="manifest_path"})!=prior_model_stage["manifest"].get("request_sha256") or
      prior_export_request.get("model_task_id")!=prior_model_task.get("task_id") or
      prior_export_request.get("expected_model_producer")!=prior_model_task.get("expected_producer") or
      prior_export_request.get("allow_controlled_test")!=prior_model_task.get("allow_controlled_test")):
   raise WorkflowError("model_task_stale","Prior model task no longer matches its original bound export request.")
  prior_registration=prior_model_stage["manifest"]
  if any(prior_registration.get(key)!=job["manifest"].get(key) for key in ("job_id","input_identity","standard_id","edition","source_sha256")):
   raise WorkflowError("model_task_stale","Prior model task belongs to a different registered source identity.")
  input_paths["prior_model_task_stage_manifest"]=prior_model_stage_path
  input_paths["prior_model_task"]=prior_model_task_path
  input_paths["model_result"]=resolve_local_path(req["model_result_path"],require_exists=True)
 if model_categories and (importing_model or (req.get("model_task_id") and req.get("expected_model_producer"))):
  registration=job["manifest"]
  source_pdf=resolve_local_path(str(registration["source_pdf"]),require_exists=True)
  revision_items=[]
  if req["stage_kind"]=="source":
   from pypdf import PdfReader
   from source_contract import validate_stage
   candidate_stage=source_candidate_stage
   if candidate_stage is None:
    original_candidate_path=resolve_local_path(active[req["pause_event_ids"][0]]["target_stage_manifest_path"],require_exists=True)
    candidate_stage=validate_stage(original_candidate_path)
   candidate_path=candidate_stage["output_paths"].get("candidates.json")
   if not candidate_path: raise WorkflowError("recheck_source_mismatch","Source model task requires a committed typed candidate.")
   candidate=load_json(candidate_path); source_kind=candidate.get("producer",{}).get("execution_kind")
   input_kind=candidate.get("input_kind")
   block_by_id={block.get("block_id"):block for block in candidate.get("blocks",[]) if isinstance(block,dict)}
   candidate_pages={page.get("pdf_page"):page for page in candidate.get("pages",[]) if isinstance(page,dict)}
   reader=PdfReader(str(source_pdf),strict=True)
   if reader.is_encrypted or len(reader.pages)!=registration["physical_pages"]:
    raise WorkflowError("recheck_source_mismatch","Source model task requires the complete registered physical PDF.")
   for item_id in population_ids:
    page_number=int(item_id.split(":",1)[1]); page=candidate_pages.get(page_number)
    ids=page.get("block_ids",[]) if page else []
    revision_text="\n".join(block_by_id[block_id]["original_text"] for block_id in ids if block_id in block_by_id)
    source_text=reader.pages[page_number-1].extract_text() or None
    source_locator={"pdf_path":str(source_pdf),"pdf_sha256":registration["source_sha256"],"pdf_page":page_number}
    image_name=page.get("image_path") if page else None
    image_path=candidate_stage["output_paths"].get(image_name) if isinstance(image_name,str) else None
    if image_path is not None and page is not None:
     image_sha256=page.get("image_sha256")
     if not isinstance(image_sha256,str) or hash_file(image_path)!=image_sha256:
      raise WorkflowError("revision_scope_mismatch","OCR page image no longer matches the committed image hash.")
     source_locator.update({"image_path":str(image_path),"image_sha256":image_sha256})
     input_paths[f"model_source_image_page_{page_number}"]=image_path
    revision_items.append({"item_id":item_id,"source_text":source_text,"revision_text":revision_text,
     "source_text_sha256":hashlib.sha256(source_text.encode("utf-8")).hexdigest() if source_text is not None else None,
     "revision_text_sha256":hashlib.sha256(revision_text.encode("utf-8")).hexdigest(),
     "source_locator":source_locator})
   revision_content_sha256=source_revision["content_sha256"] if source_revision else _hash([{"item_id":item["item_id"],"sha256":item["revision_text_sha256"]} for item in revision_items])
   source_execution_kind=source_kind
   test_only=input_kind=="synthetic" or source_kind=="controlled_test"
  else:
   if revision_doc is None or translation_context is None:
    raise WorkflowError("revision_candidate_required","Translation model recheck requires a complete revised translation candidate.")
   article_path=resolve_local_path(active[req["pause_event_ids"][0]]["target_stage_manifest_path"],require_exists=True)
   article_manifest=load_json(article_path)
   candidate_role=next((item for item in article_manifest.get("inputs",[]) if isinstance(item,dict) and item.get("role")=="candidate_stage_manifest"),None)
   if not candidate_role: raise WorkflowError("revision_scope_mismatch","Translation model task requires the source candidate bound to its article stage.")
   from source_contract import validate_stage
   candidate_stage=validate_stage(resolve_local_path(candidate_role["path"],require_exists=True))
   candidate=load_json(candidate_stage["output_paths"]["candidates.json"])
   source_execution_kind=candidate.get("producer",{}).get("execution_kind")
   input_kind=revision_doc["input_kind"]
   blocks={block["block_id"]:block for block in translation_context["blocks"]}
   for item in revision_doc["blocks"]:
    block=blocks[item["block_id"]]; source_text=block["original_text"]; revision_text=item["translation"]
    page_number=block.get("source",{}).get("pdf_page")
    revision_items.append({"item_id":"block:"+item["block_id"],"source_text":source_text,"revision_text":revision_text,
     "source_text_sha256":hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
     "revision_text_sha256":hashlib.sha256(revision_text.encode("utf-8")).hexdigest(),
     "source_locator":{"pdf_path":str(source_pdf),"pdf_sha256":registration["source_sha256"],"pdf_page":page_number,"block_id":item["block_id"]}})
   revision_content_sha256=_hash([{"item_id":"block:"+item["block_id"],"sha256":item["translation_sha256"]} for item in revision_doc["blocks"]])
   test_only=bool(revision_doc["test_only"] or source_execution_kind=="controlled_test" or input_kind=="synthetic")
  from quality_recheck_model import build_model_task
  model_context={"job_id":registration["job_id"],"input_identity":registration["input_identity"],"standard_id":registration["standard_id"],"edition":registration["edition"],
   "source_sha256":registration["source_sha256"],"input_kind":input_kind,"source_execution_kind":source_execution_kind,"test_only":test_only,
   "stage_kind":req["stage_kind"],"pause_event_refs":[{"event_id":active[event_id]["event_id"],"event_sha256":active[event_id]["event_sha256"]} for event_id in req["pause_event_ids"]],
   "population_sha256":population_sha256,"revision_content_sha256":revision_content_sha256,"rules_sha256":rules_signature,"items":revision_items,"check_categories":sorted(model_categories)}
  task_id=prior_export_request["model_task_id"] if prior_export_request is not None else req["model_task_id"]
  expected_producer=prior_export_request["expected_model_producer"] if prior_export_request is not None else req["expected_model_producer"]
  model_task=build_model_task(model_context,task_id=task_id,expected_producer=expected_producer,allow_controlled_test=req["allow_controlled_test"])
  if prior_model_task is not None and model_task!=prior_model_task:
   raise WorkflowError("model_task_stale","Prior model task no longer matches the current pauses, population, source, revision, or rules.")
  if prior_model_task is not None:
   from quality_recheck_model import evaluate_model_result
   model_result=load_json(resolve_local_path(req["model_result_path"],require_exists=True))
   if not isinstance(model_result,dict): raise WorkflowError("model_result_invalid","Model result must be a JSON object.")
   for trace_index,reference in enumerate(model_result.get("evidence_refs",[])):
    if isinstance(reference,dict) and reference.get("kind")=="codex_task_trace" and isinstance(reference.get("path"),str):
     trace_path=resolve_local_path(reference["path"],require_exists=True)
     input_paths[f"model_trace_{trace_index}"]=trace_path
     from workflow_contract import load_workflow_request
     trace_doc=load_workflow_request(trace_path,"workflow_trace")
     raw_record=trace_doc.get("raw_record")
     if isinstance(raw_record,dict) and isinstance(raw_record.get("path"),str):
      input_paths[f"model_trace_raw_record_{trace_index}"]=resolve_local_path(raw_record["path"],require_exists=True)
   model_report=evaluate_model_result(model_task,model_result)
   model_report["schema_version"]="1.0"
   if model_report.get("status")=="new_defect": has_defects=True
   if model_report.get("status")!="clear": has_unresolved=True
   else:
    semantic_rule={"number":"numbers","unit":"units"}
    for item_result in model_report.get("items",[]):
     item_id=item_result.get("item_id")
     if item_id not in item_checks: raise WorkflowError("model_result_scope_mismatch","Model result contains an item outside the full current population.")
     for check in item_result.get("checks",[]):
      category=check.get("category"); check_status=check.get("status")
      if category not in model_categories: continue
      matching_rule=semantic_rule.get(category,category)
      item_checks[item_id]=[entry for entry in item_checks[item_id] if not (entry.get("status")=="unresolved" and entry.get("rule") in {matching_rule,"unknown"} and (not entry.get("finding_ids") or entry.get("finding_ids")==["source_text_unavailable"]) and (entry.get("finding_ids")!=["source_text_unavailable"] or check_status=="checked"))]
      finding_rows=check.get("findings",[])
      item_checks[item_id].append({"rule":f"model:{category}","status":"defect" if check_status=="checked" and finding_rows else "clear" if check_status=="checked" else "unresolved","finding_ids":[f"model:{category}:{index}" for index,_ in enumerate(finding_rows)] if check_status=="checked" else []})
    has_unresolved=any(check.get("status")=="unresolved" for checks in item_checks.values() for check in checks)
    has_defects=has_defects or any(check.get("status")=="defect" for checks in item_checks.values() for check in checks)
    resolution_eligible=not has_defects and not has_unresolved
 if importing_model and not model_categories:
  raise WorkflowError("model_task_stale","A prior model task cannot be imported when the current pause set has no semantic checks.")
 if model_task is not None and model_report is None:
  has_unresolved=True
  resolution_eligible=False
 report={"schema_version":"1.0","purpose":"diagnostic_recheck","status":"new_defect" if has_defects else "waiting_model" if model_task is not None and (model_report is None or model_report.get("status")=="waiting_model") else "unresolved" if has_unresolved else "awaiting_human_review","stage_kind":req["stage_kind"],
  "pause_event_refs":[{"event_id":event["event_id"],"event_sha256":event["event_sha256"]} for event,_ in plans],
  "population_sha256":population_sha256,"population_ids":population_ids,
  "items":[{"item_id":item,"status":("unresolved" if any(check["status"]=="unresolved" for check in item_checks[item]) else "defect" if any(check["status"]=="defect" for check in item_checks[item]) else "clear"),"reason":"itemized_same_class_recheck_result","checks":item_checks[item]} for item in population_ids],
  "recheck_tool":{"name":"quality_control","version":"1.0","rule_signature":rules_signature},
  "resolution_eligible":resolution_eligible}
 if model_report is not None: report["model_recheck"]=model_report
 if source_revision is not None:
  report["accepted_revision"]=source_revision
 elif revision_doc is not None and revision_path is not None:
  revision_content=[{"item_id":"block:"+item["block_id"],"sha256":item["translation_sha256"]} for item in revision_doc["blocks"]]
  report["accepted_revision"]={"kind":"translation_candidate","path":str(revision_path),"sha256":hash_file(revision_path),
   "content_sha256":_hash(revision_content),"item_content_sha256":revision_content,"input_kind":revision_doc["input_kind"],
   "execution_kind":revision_doc["execution_kind"],"evidence_kind":revision_doc["evidence_kind"],"test_only":revision_doc["test_only"],
   "source_basis_manifest_sha256":translation_source_basis}
 review={"schema_version":"1.0","scope":"full_population","required_item_ids":population_ids,
  "review_status":"awaiting_itemized_review"}
 categories_by_item=[]
 risk_by_item={}
 for _,plan in plans:
  for row in plan.get("population",[]):
   if isinstance(row,dict) and isinstance(row.get("item_id"),str): risk_by_item[row["item_id"]]=row.get("risk_tier","unknown")
 for item_id in population_ids:
  categories={"source_review" if req["stage_kind"]=="source" else "translation_review"}
  defects={event["defect_type"] for event,plan in plans if item_id in plan.get("union_ids",[])}
  if defects & {"obligation","negation","condition","exception"}: categories.add("engineering_review")
  if "reference" in defects: categories.add("reference_review")
  tier=risk_by_item.get(item_id,"unknown")
  if tier in {"engineering","safety_critical"}: categories.add("engineering_review")
  if tier in {"safety_critical","unknown"}: categories.add("safety_review")
  if "unknown" in defects or tier=="unknown": categories.add("engineering_review")
  if "unknown" in defects: categories.add("safety_review")
  categories_by_item.append({"item_id":item_id,"required_categories":sorted(categories)})
 review["required_categories_by_item"]=categories_by_item
 validate_workflow_document(report,"quality_control_recheck_report")
 validate_workflow_document(review,"quality_control_required_human_review")
 input_records=[]; seen=set()
 for role,source in input_paths.items():
  resolved=resolve_local_path(str(source),require_exists=True)
  if str(resolved) in seen: continue
  seen.add(str(resolved)); input_records.append({"role":role,"path":str(resolved),"sha256":hash_file(resolved)})
 outputs={"recheck-report.json":canonical_json(report),"required-human-review.json":canonical_json(review),"rules-manifest.json":canonical_json(rules_manifest)}
 if model_task is not None: outputs["recheck-model-task.json"]=canonical_json(model_task)
 output_records=[{"path":name,"sha256":hashlib.sha256(data).hexdigest()} for name,data in outputs.items()]
 stage_dir=resolve_workflow_stage_directory(job,req["stage_id"])
 record=build_workflow_stage_record(job=job,stage_id=req["stage_id"],stage_type="quality_recheck",
  request={key:value for key,value in req.items() if key!="manifest_path"},inputs=input_records,outputs=output_records)
 commit_workflow_stage(stage_dir=stage_dir,record=record,output_bytes=outputs)
 return _response("blocked","waiting_model" if model_task is not None and (model_report is None or model_report.get("status")=="waiting_model") else "recheck_requires_review",output_files=[str(stage_dir/name) for name in outputs],
  stage_manifest=str(stage_dir/"stage-manifest.json"),pause_event_ids=req["pause_event_ids"],
  next_steps=["Run the independent full-population model recheck and bind its traced result before any human review or recovery." if model_task is not None else "Run and bind full-population same-class checks, then collect every required item-level human review; no ordinary consumption is authorized."])

def _resume(path:Path)->int:
 from workflow_contract import load_workflow_request,validate_workflow_stage
 req=load_workflow_request(path,"quality_control_resume_request")
 job=validate_workflow_job(Path(req["manifest_path"]))
 request_hash=_hash(req)
 existing_events=_load_chain(job)
 prior_resolution=next((event for event in existing_events if event["event_id"]==req["stage_id"]),None)
 if prior_resolution is not None:
  if prior_resolution.get("event_kind")!="resolution" or prior_resolution.get("request_sha256")!=request_hash:
   raise WorkflowError("event_id_conflict","Resolution event ID already exists for a different request.")
  current=_state_for_history(existing_events,stage_kind=req["stage_kind"])
  return _response("complete","idempotent_resume",output_files=[str(Path(job["job_dir"])/"control-events"/req["stage_id"]/("event.json"))],event_sha256=prior_resolution["event_sha256"],quality_epoch=current["quality_epoch"],paused=current["paused"])
 state=resolve_quality_control(job["manifest_path"],stage_kind=req["stage_kind"],purpose="resume_evaluate")
 current_active={event["event_id"]:event["event_sha256"] for event in state["pause_events"]}
 refs={item["event_id"]:item["event_sha256"] for item in req["pause_event_refs"]}
 if refs!=current_active or not refs:
  raise WorkflowError("resume_pause_scope_mismatch","Resume must bind every currently active pause affecting this phase by exact ID and hash.")
 if not req["allow_controlled_test"] and _requires_controlled_authorization(job,state["pause_events"]):
  raise WorkflowError("controlled_test_forbidden","Current authorization does not permit resuming this controlled or synthetic quality lineage.")
 recheck_path=resolve_local_path(req["recheck_stage_manifest_path"],require_exists=True)
 stage=validate_workflow_stage(recheck_path,expected_stage_type="quality_recheck",allow_controlled_test=req["allow_controlled_test"])
 request_role=next((item for item in stage["manifest"].get("inputs",[]) if isinstance(item,dict) and item.get("role")=="recheck_request"),None)
 if not request_role:
  raise WorkflowError("resume_recheck_stale","Recheck stage does not bind its original public request for deterministic recomputation.")
 request_path=resolve_local_path(request_role["path"],require_exists=True)
 import contextlib,io
 with contextlib.redirect_stdout(io.StringIO()):
  _recheck(request_path)
 stage=validate_workflow_stage(recheck_path,expected_stage_type="quality_recheck",allow_controlled_test=req["allow_controlled_test"])
 report=load_json(stage["output_paths"]["recheck-report.json"])
 review=load_json(stage["output_paths"]["required-human-review.json"])
 expected_refs=[{"event_id":event["event_id"],"event_sha256":event["event_sha256"]} for event in state["pause_events"]]
 if report.get("purpose")!="diagnostic_recheck" or report.get("stage_kind")!=req["stage_kind"] or report.get("pause_event_refs")!=expected_refs:
  raise WorkflowError("resume_recheck_stale","Recheck report does not bind the current exact pause set and phase.")
 required=review.get("required_item_ids")
 supplied={item["item_id"]:item for item in req["reviewer_events"]}
 if not isinstance(required,list) or not required or len(supplied)!=len(req["reviewer_events"]) or set(supplied)!=set(required):
  raise WorkflowError("human_review_incomplete","Every required population item needs exactly one item-level review event.")
 required_categories={item["item_id"]:item["required_categories"] for item in review.get("required_categories_by_item",[]) if isinstance(item,dict)}
 if set(required_categories)!=set(required) or any(sorted(supplied[item_id].get("review_categories",[]))!=sorted(required_categories[item_id]) for item_id in required):
  raise WorkflowError("human_review_incomplete","Every item requires the complete fixed professional review-category coverage.")
 if any(item["verdict"]!="accepted" for item in supplied.values()):
  raise WorkflowError("human_review_unresolved","Rejected or unresolved item reviews cannot resume a batch.")
 for item in supplied.values():
  evidence=resolve_local_path(item["evidence"]["path"],require_exists=True)
  if is_link_or_reparse(evidence) or not evidence.is_file() or hash_file(evidence)!=item["evidence"]["sha256"]:
   raise WorkflowError("human_review_evidence_invalid","Reviewer evidence is missing, unsafe, or changed.")
  if item["evidence_kind"]=="actual" and (job["manifest"].get("input_kind")=="synthetic" or req["allow_controlled_test"] or stage["manifest"].get("test_only",False)):
   raise WorkflowError("human_review_evidence_invalid","Controlled or synthetic evidence cannot be relabeled as actual review.")
 if report.get("resolution_eligible") is not True or report.get("status")!="awaiting_human_review" or any(item.get("status")!="clear" for item in report.get("items",[])):
  raise WorkflowError("resume_recheck_unresolved","New defects or unresolved rules prevent batch recovery.")
 accepted=report.get("accepted_revision"); requested=req["accepted_revision"]
 if not isinstance(accepted,dict) or any(requested.get(key)!=accepted.get(key) for key in requested):
  raise WorkflowError("resume_revision_stale","Accepted revised candidate does not match the committed full-population recheck.")
 revision_hashes={item["item_id"]:item["sha256"] for item in accepted["item_content_sha256"]}
 report_hash=hash_file(stage["output_paths"]["recheck-report.json"])
 if any(item["recheck_report_sha256"]!=report_hash or item["revision_content_sha256"]!=revision_hashes.get(item["item_id"]) for item in supplied.values()):
  raise WorkflowError("human_review_stale","Every review must bind the exact recheck report and revised item content.")
 if accepted["test_only"] and any(item["evidence_kind"]!="test_only" for item in supplied.values()):
  raise WorkflowError("human_review_evidence_invalid","Test-only revision lineage requires test-only human review events.")
 if not accepted["test_only"] and any(item["evidence_kind"]!="actual" for item in supplied.values()):
  raise WorkflowError("human_review_evidence_invalid","Actual revision lineage requires explicitly supplied actual review facts.")
 if not _safe_event_id(req["stage_id"]): raise WorkflowError("quality_event_invalid","Resolution event id is not a safe event identifier.")
 root=Path(job["job_dir"])/"control-events"; root=resolve_local_path(str(root),require_exists=True)
 target=root/req["stage_id"]; lock=root/".write.lock"
 if is_link_or_reparse(lock): raise WorkflowError("control_chain_invalid","Quality writer lock cannot be a link or reparse point.")
 try: fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
 except FileExistsError: raise WorkflowError("control_lock_held","A quality-control writer lock exists; manual inspection is required.")
 os.close(fd)
 try:
  current_events=_load_chain(job,allow_writer_lock=True)
  prior_resolution=next((event for event in current_events if event["event_id"]==req["stage_id"]),None)
  if prior_resolution is not None:
   lock.unlink()
   if prior_resolution.get("event_kind")=="resolution" and prior_resolution.get("request_sha256")==request_hash:
    current=_state_for_history(current_events,stage_kind=req["stage_kind"])
    return _response("complete","idempotent_resume",output_files=[str(target/"event.json")],event_sha256=prior_resolution["event_sha256"],quality_epoch=current["quality_epoch"],paused=current["paused"])
   raise WorkflowError("event_id_conflict","Resolution event ID already exists for a different request.")
  if target.exists(): raise WorkflowError("event_id_conflict","Resolution event ID already exists.")
  locked_state=_state_for_history(current_events,stage_kind=req["stage_kind"])
  locked_active={event["event_id"]:event["event_sha256"] for event in locked_state["pause_events"]}
  if refs!=locked_active or not refs:
   raise WorkflowError("resume_pause_scope_mismatch","Active pauses changed while validating the resume request.")
  registration=job["manifest"]
  event={"schema_version":"1.0","event_kind":"resolution","event_id":req["stage_id"],"request_sha256":_hash(req),"stage_kind":req["stage_kind"],
   "job_id":registration["job_id"],"input_identity":registration["input_identity"],"standard_id":registration["standard_id"],"edition":registration["edition"],"source_sha256":registration["source_sha256"],
   "resolved_pause_refs":[{"event_id":item["event_id"],"event_sha256":item["event_sha256"]} for item in req["pause_event_refs"]],
   "recheck_stage_manifest_path":str(recheck_path),"recheck_stage_sha256":hash_file(recheck_path),"accepted_revision":accepted,
   "reviewer_events":req["reviewer_events"],"sequence":len(current_events)+1,"previous_event_sha256":current_events[-1]["event_sha256"] if current_events else "0"*64}
  event["event_sha256"]=_hash(event)
  from workflow_contract import validate_workflow_document
  validate_workflow_document(event,"quality_control_resolution_event")
  target.mkdir(exist_ok=False); (target/"event.json").write_bytes(canonical_json(event)); (target/"manifest.json").write_bytes(canonical_json({"schema_version":"1.0","event_id":req["stage_id"],"event_sha256":hash_file(target/"event.json")}))
  lock.unlink()
 except Exception: raise
 new_state=resolve_quality_control(job["manifest_path"],stage_kind=req["stage_kind"],purpose="integrity_only")
 return _response("complete","resumed",output_files=[str(target/"event.json"),str(target/"manifest.json")],event_sha256=event["event_sha256"],quality_epoch=new_state["quality_epoch"])

def main(argv:list[str]|None=None)->int:
 configure_utf8_output(); parser=argparse.ArgumentParser(description=__doc__); subs=parser.add_subparsers(dest="command",required=True)
 for name in ("record","status","recheck","resume"):
  sub=subs.add_parser(name); sub.add_argument("--request",required=True,type=Path)
 args=parser.parse_args(argv)
 try:
  path=resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd()/args.request),require_exists=True)
  return _record(path) if args.command=="record" else _status(path) if args.command=="status" else _recheck(path) if args.command=="recheck" else _resume(path)
 except WorkflowError as e: return _response("conflict" if e.code=="event_id_conflict" else "blocked" if e.code in {"quality_paused","control_lock_held","control_chain_invalid","recheck_requires_review","human_review_incomplete","human_review_unresolved","resume_revision_validation_required","resume_recheck_unresolved","human_review_stale"} else "rejected",e.code,message=str(e))
 except (ContractError,OSError,ValueError,KeyError,TypeError) as error: return _response("rejected","request_or_filesystem_error",message=str(error))
if __name__=="__main__": raise SystemExit(main())
