"""Source-bound requirement extraction handoff and immutable import."""
from __future__ import annotations
import argparse, hashlib, json, re
from pathlib import Path
from typing import Any
from job_contract import ContractError, canonical_json, hash_file, resolve_local_path
from json_io import configure_utf8_output
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_current_quality_chain,
    validate_pending_review_scope, validate_workflow_document, validate_workflow_job, validate_workflow_stage)
from workflow_task import validate_task_execution

def sha(data: bytes) -> str: return hashlib.sha256(data).hexdigest()
def _risk_entry(item: dict[str,Any], source_mode: str) -> dict[str,Any] | None:
    risk=item.get("risk_tier","unknown"); unclassified=(item.get("requirement_level")=="unknown" or item.get("applicability")=="unknown" or not item.get("topic_id") or not item.get("test_item_ids"))
    if risk not in {"engineering","safety_critical","unknown"} and not unclassified and source_mode!="pending_review": return None
    return {"requirement_id":item["requirement_id"],"risk_tier":"unknown" if unclassified else risk,"source_status":item["source_status"],"status":"professional_review_required"}

def _package_groups(requirements: list[dict[str,Any]]) -> dict[str,list[dict[str,Any]]]:
    groups: dict[str,list[dict[str,Any]]]={}
    for item in requirements:
        topic=item.get("topic_id")
        if topic:
            groups.setdefault(topic,[]).append({"requirement_id":item["requirement_id"],"item_ids":item.get("test_item_ids",[]),"content_sha256":sha(canonical_json(item))})
    return groups
def response(status: str, code: str, files: list[str] | None = None) -> int:
    print(json.dumps({"status":status,"code":code,"output_files":files or [],"next_steps":[] if status=="complete" else ["Inspect the source and task evidence; retry with a new stage_id."]},ensure_ascii=False,sort_keys=True))
    return {"complete":0,"blocked":2,"rejected":3,"conflict":4}[status]

def current_scope(manifest_path: Path, advance_path: Path, candidate_path: Path, block_ids: list[str], *, source_mode: str, allow_controlled_test: bool) -> dict[str,Any]:
    if source_mode=="ready":
        quality=validate_current_quality_chain(manifest_path,advance_path,candidate_path,block_ids,allow_controlled_test=allow_controlled_test)
        if set(block_ids)!={block["block_id"] for block in quality["blocks"]}: raise WorkflowError("scope_mismatch","Requirements task scope must equal the full ready_for_draft scope.")
        return quality
    if source_mode!="pending_review": raise WorkflowError("source_mode_invalid","source_mode must be ready or pending_review.")
    return validate_pending_review_scope(manifest_path,advance_path,candidate_path,block_ids,allow_controlled_test=allow_controlled_test)

def _export(path: Path) -> int:
    req=load_workflow_request(path,"requirements_draft_export_request")
    job=validate_workflow_job(Path(req["manifest_path"]))
    quality=current_scope(Path(req["manifest_path"]),Path(req["source_advance_manifest_path"]),Path(req["candidate_stage_manifest_path"]),req["block_ids"],source_mode=req["source_mode"],allow_controlled_test=req["allow_controlled_test"])
    byid={b["block_id"]:b for b in quality["blocks"]}
    if len(req["block_ids"])!=len(byid): raise WorkflowError("scope_mismatch","Requirements task block identities must be unique.")
    blocks=[byid[x] for x in req["block_ids"]]
    task={"schema_version":"1.0","task_id":req["task_id"],"task_kind":"requirements","prompt_version":"requirements-1.0","job_id":job["manifest"]["job_id"],"input_identity":job["manifest"]["input_identity"],"standard_id":job["manifest"]["standard_id"],"edition":job["manifest"]["edition"],"source_sha256":job["manifest"]["source_sha256"],"block_ids":req["block_ids"],"blocks":blocks,"source_mode":req["source_mode"],"dependencies":quality["dependency_hashes"],"expected_producer":req["expected_producer"],"input_kind":quality["input_kind"],"execution_kind":quality["execution_kind"],"test_only":quality["test_only"],"manifest_path":str(job["manifest_path"]),"source_advance_manifest_path":str(quality["advance_manifest_path"]),"candidate_stage_manifest_path":str(quality["candidate_manifest_path"]),"allow_controlled_test":req["allow_controlled_test"]}
    task["input_sha256"]=sha(canonical_json({"blocks":blocks,"job_id":task["job_id"],"input_identity":task["input_identity"],"source_sha256":task["source_sha256"],"dependencies":task["dependencies"]}))
    task["request_sha256"]=sha(canonical_json({k:v for k,v in task.items() if k not in {"request_sha256","manifest_path","source_advance_manifest_path","candidate_stage_manifest_path","allow_controlled_test"}}))
    validate_workflow_document(task,"requirements_draft_task")
    task_bytes=canonical_json(task); task_md=("# Requirements extraction task\n\nExtract atomic requirements using only the source text. Preserve uncertainty and do not infer facts from translations. Every summary, field, condition, and exception must cite exact source spans.\n\n```json\n"+task_bytes.decode()+"```\n").encode()
    status=canonical_json({"schema_version":"1.0","task_id":task["task_id"],"task_kind":"requirements","status":"waiting_model","human_reviewed":False,"execution_evidence_status":"not_observed","test_only":quality["test_only"]})
    out={"task.json":task_bytes,"task.md":task_md,"task-status.json":status}; stage_dir=resolve_workflow_stage_directory(job,req["stage_id"])
    inputs=[{"role":"source_advance_manifest","path":str(quality["advance_manifest_path"]),"sha256":hash_file(quality["advance_manifest_path"])},{"role":"candidate_stage_manifest","path":str(quality["candidate_manifest_path"]),"sha256":hash_file(quality["candidate_manifest_path"])}]
    record=build_workflow_stage_record(job=job,stage_id=req["stage_id"],stage_type="requirements_export",request=req,inputs=inputs,outputs=[{"path":k,"sha256":sha(v)} for k,v in sorted(out.items())])
    created=commit_workflow_stage(stage_dir=stage_dir,record=record,output_bytes=out)
    return response("complete","exported" if created else "idempotent",[*out,"stage-manifest.json"])

def _validate_spans(row: dict[str,Any], source: dict[str,str]) -> list[dict[str,Any]]:
    spans=row.get("source_spans")
    if not isinstance(spans,list) or not spans: raise WorkflowError("span_missing","Each requirement must bind source spans.")
    checked=[]
    for span in spans:
        if set(span)!={"block_id","start","end","quote"} or span["block_id"] not in source or type(span["start"]) is not int or type(span["end"]) is not int:
            raise WorkflowError("span_invalid","A source span has an invalid shape or block reference.")
        text=source[span["block_id"]]
        if span["start"]<0 or span["end"]<=span["start"] or span["end"]>len(text) or text[span["start"]:span["end"]]!=span["quote"]:
            raise WorkflowError("span_mismatch","Source span quote does not exactly match the original Unicode text slice.")
        checked.append(span)
    return checked

def _import(path: Path) -> int:
    req=load_workflow_request(path,"requirements_draft_import_request"); job=validate_workflow_job(Path(req["manifest_path"]))
    stage=validate_workflow_stage(Path(req["task_stage_manifest_path"]),expected_stage_type="requirements_export",allow_controlled_test=req["allow_controlled_test"])
    task=load_workflow_request(stage["output_paths"]["task.json"],"requirements_draft_task")
    if task["manifest_path"]!=str(job["manifest_path"]): raise WorkflowError("task_job_mismatch","Task does not match the requested registered job.")
    quality=current_scope(Path(task["manifest_path"]),Path(task["source_advance_manifest_path"]),Path(task["candidate_stage_manifest_path"]),task["block_ids"],source_mode=task["source_mode"],allow_controlled_test=req["allow_controlled_test"])
    expected_input=sha(canonical_json({"blocks":task["blocks"],"job_id":task["job_id"],"input_identity":task["input_identity"],"source_sha256":task["source_sha256"],"dependencies":task["dependencies"]}))
    expected_request=sha(canonical_json({k:v for k,v in task.items() if k not in {"request_sha256","manifest_path","source_advance_manifest_path","candidate_stage_manifest_path","allow_controlled_test"}}))
    if quality["blocks"]!=task["blocks"] or quality["dependency_hashes"]!=task["dependencies"] or expected_input!=task["input_sha256"] or expected_request!=task["request_sha256"]: raise WorkflowError("stale_task","Source, upstream stage or task scope changed after export; export a new task.")
    result_path=resolve_local_path(req["result_path"],require_exists=True); result=load_workflow_request(result_path,"requirements_draft_result")
    if result["task_id"]!=task["task_id"] or result["task_kind"]!="requirements" or result["request_sha256"]!=task["request_sha256"] or result["input_sha256"]!=task["input_sha256"]: raise WorkflowError("result_task_mismatch","Result does not match its exported task.")
    if result["producer"]["model"]!=task["expected_producer"]["model"] or result["producer"]["effort"]!=task["expected_producer"]["effort"]: raise WorkflowError("producer_mismatch","Result producer differs from the exported expectation.")
    if not validate_task_execution(task,result,stage): return response("blocked","waiting_model")
    source={b["block_id"]:b["original_text"] for b in task["blocks"]}; rows=result["result"].get("requirements")
    if not isinstance(rows,list): raise WorkflowError("requirements_invalid","Result must contain a requirements list.")
    requirements=[]
    for row in rows:
        spans=_validate_spans(row,source)
        if not isinstance(row.get("fields"),list) or any(not isinstance(field,dict) for field in row["fields"]): raise WorkflowError("requirements_invalid","Requirement fields must be an array of objects with source spans.")
        for attr in ("conditions","exceptions"):
            if attr in row and (not isinstance(row[attr],list) or any(not isinstance(fact,dict) for fact in row[attr])): raise WorkflowError("requirements_invalid",f"Requirement {attr} must be an array of objects.")
        for attr in ("fields","conditions","exceptions"):
            for fact in row.get(attr,[]) or []: _validate_spans({"source_spans":fact.get("source_spans")},source)
        if row.get("block_id") not in source or not isinstance(row.get("summary"),str) or not row["summary"].strip() or any(key not in row for key in ("requirement_level","applicability","fields","risk_tier","rationale","topic_id")): raise WorkflowError("requirements_invalid","Requirement summary, block identity, or required classification is missing.")
        rid="REQ-"+sha(canonical_json({"identity":task["input_identity"],"source_sha256":task["source_sha256"],"block_id":row["block_id"],"source_spans":spans,"summary":row["summary"]}))[:24]
        item={**row,"requirement_id":rid,"source_spans":spans,"task_id":task["task_id"],"human_reviewed":False,"source_status":"ready_for_draft"}
        if task["source_mode"]=="pending_review": item["source_status"]="source_pending_review"
        itemid=row.get("test_item_ids",[])
        if not isinstance(itemid,list) or any(not isinstance(value,str) or not value for value in itemid): raise WorkflowError("package_scope_invalid","test_item_ids must contain explicit non-empty strings.")
        requirements.append(item)
    if len({item["requirement_id"] for item in requirements})!=len(requirements): raise WorkflowError("duplicate_requirement","Identical source-backed requirement identities must be resolved explicitly.")
    risk=[entry for item in requirements if (entry:=_risk_entry(item,task["source_mode"])) is not None]
    groups=_package_groups(requirements)
    outreq={"schema_version":"1.0","job_id":task["job_id"],"input_identity":task["input_identity"],"standard_id":task["standard_id"],"edition":task["edition"],"source_sha256":task["source_sha256"],"task_id":task["task_id"],"source_mode":task["source_mode"],"pass_eligible":task["source_mode"]!="pending_review" and not risk,"requirements":requirements}
    report={"schema_version":"1.0","task_id":task["task_id"],"attempt_id":req["attempt_id"],"status":"imported","execution_evidence_status":"record_bound_not_authenticated","evidence_kind":"test_only" if result["producer"]["execution_kind"]=="controlled_test" else "actual","test_only":bool(task["test_only"] or result["producer"]["execution_kind"]=="controlled_test"),"human_reviewed":False}
    validate_workflow_document(outreq,"requirements_draft_document")
    risk_doc={"schema_version":"1.0","items":risk}; validate_workflow_document(risk_doc,"requirements_draft_risk_queue")
    validate_workflow_document(report,"workflow_import_report")
    packages={"schema_version":"1.0","source_mode":task["source_mode"],"pass_eligible":outreq["pass_eligible"],"topics":groups}
    validate_workflow_document(packages,"requirements_draft_package_candidates")
    out={"result.json":canonical_json({"schema_version":"1.0","task_id":task["task_id"],"attempt_id":req["attempt_id"],"task_stage_manifest_path":str(Path(req["task_stage_manifest_path"]).resolve()),"result":result,"trace_refs":result["evidence_refs"]}),"import-report.json":canonical_json(report),"requirements.json":canonical_json(outreq),"risk-queue.json":canonical_json(risk_doc),"package-candidates.json":canonical_json(packages),"preview.md":("# Requirements draft preview\n\n"+"\n".join(f"- {r['requirement_id']}: {r['summary']} — pending review" for r in requirements)+"\n").encode()}
    stage_dir=resolve_workflow_stage_directory(job,req["stage_id"]); inputs=[{"role":"task_stage_manifest","path":str(Path(req["task_stage_manifest_path"]).resolve()),"sha256":hash_file(Path(req["task_stage_manifest_path"]))},{"role":"result","path":str(result_path),"sha256":hash_file(result_path)}]
    for ref in result["evidence_refs"]:
        trace_path=resolve_local_path(ref["path"],require_exists=True); trace_value=load_workflow_request(trace_path,"workflow_trace")
        raw_path=resolve_local_path(trace_value["raw_record"]["path"],require_exists=True)
        inputs.extend([{"role":"trace","path":str(trace_path),"sha256":ref["sha256"]},{"role":"trace_raw_record","path":str(raw_path),"sha256":trace_value["raw_record"]["sha256"]}])
    for sibling in (job["job_dir"]/"workflow-stages").glob("*/result.json"):
        if sibling==stage_dir/"result.json": continue
        try: prior=json.loads(sibling.read_text(encoding="utf-8"))
        except (OSError,ValueError): continue
        if prior.get("task_id")==task["task_id"]:
            prior_stage=validate_workflow_stage(sibling.parent/"stage-manifest.json",expected_stage_type="requirements_import",allow_controlled_test=req["allow_controlled_test"])
            load_requirements_stage(sibling.parent/"stage-manifest.json",allow_controlled_test=req["allow_controlled_test"])
            if prior.get("attempt_id")==req["attempt_id"] and prior_stage["output_paths"]["result.json"].read_bytes()==out["result.json"]: return response("complete","idempotent",["result.json","import-report.json","requirements.json","risk-queue.json","package-candidates.json","preview.md","stage-manifest.json"])
            raise WorkflowError("attempt_conflict","This task already has an import; export a new task for another attempt.")
    record=build_workflow_stage_record(job=job,stage_id=req["stage_id"],stage_type="requirements_import",request=req,inputs=inputs,outputs=[{"path":k,"sha256":sha(v)} for k,v in sorted(out.items())]); created=commit_workflow_stage(stage_dir=stage_dir,record=record,output_bytes=out)
    return response("complete","imported" if created else "idempotent",[*out,"stage-manifest.json"])

def load_requirements_stage(stage_manifest_path: Path, *, allow_controlled_test: bool=False) -> dict[str,Any]:
    """Typed consumer for a committed requirements draft and its risk queue."""
    stage=validate_workflow_stage(stage_manifest_path,expected_stage_type="requirements_import",allow_controlled_test=allow_controlled_test)
    req=load_workflow_request(stage["output_paths"]["requirements.json"],"requirements_draft_document")
    risk=load_workflow_request(stage["output_paths"]["risk-queue.json"],"requirements_draft_risk_queue")
    packages=load_workflow_request(stage["output_paths"]["package-candidates.json"],"requirements_draft_package_candidates")
    result_doc=load_workflow_request(stage["output_paths"]["result.json"],"requirements_draft_imported_result")
    roles={item["role"]:item["path"] for item in stage["manifest"]["inputs"]}; task_manifest=roles.get("task_stage_manifest"); result_path=roles.get("result")
    if not task_manifest or not result_path or result_doc["task_stage_manifest_path"]!=task_manifest: raise WorkflowError("task_lineage_invalid","Requirements import does not bind its task and result inputs.")
    imported_result=load_workflow_request(resolve_local_path(result_path,require_exists=True),"requirements_draft_result")
    if imported_result!=result_doc["result"] or imported_result.get("evidence_refs")!=result_doc.get("trace_refs"): raise WorkflowError("result_lineage_invalid","Saved result differs from its bound result input.")
    task_stage=validate_workflow_stage(Path(task_manifest),expected_stage_type="requirements_export",allow_controlled_test=allow_controlled_test)
    task=load_workflow_request(task_stage["output_paths"]["task.json"],"requirements_draft_task")
    quality=current_scope(Path(task["manifest_path"]),Path(task["source_advance_manifest_path"]),Path(task["candidate_stage_manifest_path"]),task["block_ids"],source_mode=task["source_mode"],allow_controlled_test=allow_controlled_test)
    scope_hash=sha(canonical_json({"blocks":task["blocks"],"job_id":task["job_id"],"input_identity":task["input_identity"],"source_sha256":task["source_sha256"],"dependencies":task["dependencies"]}))
    request_hash=sha(canonical_json({k:v for k,v in task.items() if k not in {"request_sha256","manifest_path","source_advance_manifest_path","candidate_stage_manifest_path","allow_controlled_test"}}))
    if task["task_id"]!=result_doc["task_id"] or quality["blocks"]!=task["blocks"] or quality["dependency_hashes"]!=task["dependencies"] or scope_hash!=task["input_sha256"] or request_hash!=task["request_sha256"]: raise WorkflowError("stale_task","Requirements draft no longer matches current source scope.")
    if not validate_task_execution(task,imported_result,task_stage): raise WorkflowError("trace_missing","Requirements import has no bound task execution evidence.")
    source={b["block_id"]:b["original_text"] for b in task["blocks"]}
    for row in req["requirements"]:
        if row.get("task_id")!=task["task_id"]: raise WorkflowError("task_lineage_invalid","A requirement is not bound to the imported task.")
        _validate_spans(row,source)
        expected_id="REQ-"+sha(canonical_json({"identity":task["input_identity"],"source_sha256":task["source_sha256"],"block_id":row["block_id"],"source_spans":row["source_spans"],"summary":row["summary"]}))[:24]
        if row.get("requirement_id")!=expected_id: raise WorkflowError("requirement_identity_mismatch","Requirement identity does not match its bound source and spans.")
        for attr in ("fields","conditions","exceptions"):
            for fact in row.get(attr,[]) or []: _validate_spans({"source_spans":fact.get("source_spans")},source)
    expected_risk=[entry for item in req["requirements"] if (entry:=_risk_entry(item,task["source_mode"])) is not None]
    expected_pass=task["source_mode"]!="pending_review" and not expected_risk
    expected_packages={"schema_version":"1.0","source_mode":task["source_mode"],"pass_eligible":expected_pass,"topics":_package_groups(req["requirements"])}
    if risk!={"schema_version":"1.0","items":expected_risk} or packages!=expected_packages or req["pass_eligible"]!=expected_pass:
        raise WorkflowError("risk_or_package_recomputation_mismatch","Saved risk or package eligibility differs from the source-bound requirements.")
    eligible=req["pass_eligible"] and not risk["items"]
    if req["source_mode"]=="pending_review" and eligible: raise WorkflowError("pending_review_release_invalid","Pending-review requirements cannot be pass eligible.")
    if packages["source_mode"]!=req["source_mode"] or packages["pass_eligible"]!=req["pass_eligible"]:
        raise WorkflowError("package_candidate_recomputation_mismatch","Package candidates cannot weaken the source review status.")
    return {"stage":stage,"requirements":req,"risk_queue":risk,"package_candidates":packages,"pass_eligible":eligible}

def main(argv: list[str]|None=None)->int:
    configure_utf8_output(); p=argparse.ArgumentParser(description="Export/import source-bound requirement extraction tasks."); sub=p.add_subparsers(dest="command",required=True)
    for n in ("export","import"): q=sub.add_parser(n); q.add_argument("--request",required=True,type=Path)
    a=p.parse_args(argv)
    try:
        path=resolve_local_path(str(a.request if a.request.is_absolute() else Path.cwd()/a.request),require_exists=True)
        return _export(path) if a.command=="export" else _import(path)
    except WorkflowError as e: return response("conflict" if e.code in {"stage_conflict","stage_input_changed","stale_task","attempt_conflict"} else "blocked" if e.code in {"controlled_test_forbidden","block_not_ready"} else "rejected",e.code)
    except ContractError as e: return response("conflict" if e.code in {"source_hash_mismatch","policy_hash_mismatch","snapshot_recomputation_mismatch","stage_registration_mismatch","input_changed"} else "blocked" if e.code in {"controlled_test_forbidden","machine_validation_blocked"} else "rejected",e.code)
    except (OSError,ValueError,KeyError,TypeError): return response("rejected","filesystem_or_manifest_error")
if __name__=="__main__": raise SystemExit(main())
