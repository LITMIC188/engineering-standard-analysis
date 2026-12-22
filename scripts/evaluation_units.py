"""Create evaluation-only composite units from exact pending-review source spans."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
from pathlib import Path
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path
from json_io import configure_utf8_output
from source_contract import validate_stage
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_pending_review_scope,
    validate_workflow_job, validate_workflow_stage)
from workflow_task import validate_evaluation_requirements_scope


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _validate_units(raw: dict[str, Any], quality: dict[str, Any], req: dict[str, Any]) -> list[dict[str, Any]]:
    if set(raw) != {"schema_version", "units"}:
        raise WorkflowError("evaluation_units_unknown_field", "Evaluation unit input must contain only schema_version and units.")
    blocks = quality["candidate"].get("blocks", [])
    ordered = sorted(blocks, key=lambda b: (b.get("source", {}).get("pdf_page", 0), b.get("read_order", 0), b["block_id"]))
    by_id = {b["block_id"]: b for b in ordered}
    if raw.get("schema_version") != "1.0" or not isinstance(raw.get("units"), list) or not raw["units"]:
        raise WorkflowError("evaluation_units_invalid", "units input must contain a nonempty version 1.0 units array.")
    result = []
    seen_ids: set[str] = set()
    for row in raw["units"]:
        if set(row) - {"anchor_block_id", "source_spans", "display_text", "correction_note", "translation", "scoped_confirmations"}:
            raise WorkflowError("evaluation_unit_unknown_field", "Unit records cannot contain undeclared fields.")
        spans = row.get("source_spans")
        anchor = row.get("anchor_block_id")
        if not isinstance(spans, list) or len(spans) < 2 or not isinstance(anchor, str) or anchor not in by_id:
            raise WorkflowError("evaluation_unit_spans_invalid", "Each unit needs an anchor and at least two source spans.")
        reconstructed = []
        indexes = []
        prior = None
        for span in spans:
            if set(span) != {"block_id", "start", "end", "quote"}:
                raise WorkflowError("evaluation_unit_span_invalid", "Source span records must contain exactly block_id, start, end, and quote.")
            block = by_id.get(span.get("block_id"))
            start, end, quote = span.get("start"), span.get("end"), span.get("quote")
            if (block is None or type(start) is not int or type(end) is not int or start < 0 or end <= start
                    or end > len(block.get("original_text", "")) or block["original_text"][start:end] != quote):
                raise WorkflowError("evaluation_unit_span_mismatch", "Every source span must exactly match its current candidate block.")
            idx = ordered.index(block)
            if prior and (idx < prior[0] or idx > prior[0] + 1
                    or (idx == prior[0] and start != prior[1])
                    or (idx == prior[0] + 1 and (prior[1] != len(ordered[prior[0]]["original_text"]) or start != 0))):
                raise WorkflowError("evaluation_unit_order_invalid", "Source spans must follow reading order without gaps or overlap.")
            prior = (idx, end)
            indexes.append(idx); reconstructed.append(quote)
        if len(set(indexes)) != indexes[-1] - indexes[0] + 1:
            raise WorkflowError("evaluation_unit_order_invalid", "Composite spans cannot skip an intervening source block.")
        if anchor not in {s["block_id"] for s in spans}:
            raise WorkflowError("evaluation_anchor_invalid", "The anchor block must be one of the cited source spans.")
        source_langs={by_id[s["block_id"]].get("source_lang", "und") for s in spans}
        if len(source_langs)!=1:
            raise WorkflowError("evaluation_source_language_mixed","A composite unit cannot combine different source languages.")
        pending_text = {b["block_id"]: b["original_text"] for b in quality["blocks"]}
        if any(s["block_id"] not in pending_text for s in spans):
            raise WorkflowError("evaluation_source_scope_invalid", "Every span must be in pending-review scope.")
        display, note = row.get("display_text"), row.get("correction_note")
        if not isinstance(display, str) or not display.strip() or not isinstance(note, str) or not note.strip():
            raise WorkflowError("evaluation_transcription_required", "display_text and correction_note must be explicit and nonempty.")
        translation = row.get("translation")
        if not isinstance(translation, str) or not translation.strip():
            raise WorkflowError("evaluation_translation_required", "Each unit requires a nonempty translation draft.")
        confirmations = row.get("scoped_confirmations", [])
        if not isinstance(confirmations, list):
            raise WorkflowError("evaluation_confirmation_invalid", "scoped_confirmations must be an array.")
        ident = quality["job"]["manifest"]
        identity = {k: ident[k] for k in ("job_id", "input_identity", "standard_id", "edition", "source_sha256")}
        identity["pdf_sha256"] = ident["source_sha256"]
        parts = [{k: s[k] for k in ("block_id", "start", "end", "quote")} for s in spans]
        unit_id = "EU-" + _hash(canonical_json({"identity": identity, "source_parts": parts, "display_text": display}))[:24]
        if unit_id in seen_ids:
            raise WorkflowError("evaluation_unit_duplicate", "Composite source unit identities must be unique within an import.")
        seen_ids.add(unit_id)
        raw_join = "".join(reconstructed)
        anchor_req = next((r for r in req["requirements"].get("requirements", []) if r.get("block_id") == anchor and r.get("risk_tier") in {"engineering", "safety_critical"}), None)
        if anchor_req is None:
            raise WorkflowError("evaluation_risk_untyped", "Anchor requires typed engineering or safety requirement evidence.")
        confirmation_inputs = []
        for confirmation in confirmations:
            confirmation_inputs.extend(_validate_confirmation(confirmation, display, translation, spans, by_id, ident))
        result.append({"unit_id": unit_id, "block_id": unit_id, "anchor_block_id": anchor, "source_spans": spans,
            "raw_joined_text": raw_join, "raw_source_hash": _hash(raw_join.encode()), "display_text": display,
            "display_text_hash": _hash(display.encode()), "correction_note": note, "translation": translation,
            "correction_diff": [{"operation":tag,"raw_span":[i1,i2],"display_span":[j1,j2]}
                for tag,i1,i2,j1,j2 in difflib.SequenceMatcher(a=raw_join,b=display,autojunk=False).get_opcodes() if tag!="equal"],
            "translation_hash": _hash(translation.encode()), "risk_tier": anchor_req["risk_tier"],
            "source": dict(by_id[spans[0]["block_id"]].get("source", {})),
            "source_lang": next(iter(source_langs)),
            "scoped_confirmations": confirmations, "confirmation_inputs": confirmation_inputs})
    return result


def _validate_confirmation(item: dict[str, Any], display: str, translation: str,
                           spans: list[dict[str, Any]], blocks: dict[str, dict[str, Any]],
                           identity: dict[str, Any]) -> list[dict[str, str]]:
    if not isinstance(item,dict) or set(item)!={"question_path","response_path"}:
        raise WorkflowError("evaluation_confirmation_invalid","Scoped confirmation must contain question_path and response_path.")
    qpath=resolve_local_path(item["question_path"],require_exists=True); rpath=resolve_local_path(item["response_path"],require_exists=True)
    question,response=load_json(qpath),load_json(rpath); pair_path=resolve_local_path(question["pair_path"],require_exists=True)
    pair=load_json(pair_path)
    try:
        response_qpath = resolve_local_path(response.get("question_path", ""), require_exists=True)
        response_pair_path = resolve_local_path(response.get("pair_path", ""), require_exists=True)
    except ContractError as error:
        raise WorkflowError("evaluation_confirmation_hash_mismatch", "Question, response, and pair binding is invalid.") from error
    if (hash_file(pair_path)!=question.get("pair_sha256") or hash_file(qpath)!=response.get("question_sha256")
            or response.get("question_id")!=question.get("question_id") or response_qpath!=qpath
            or response_pair_path!=pair_path or response.get("pair_sha256")!=hash_file(pair_path)):
        raise WorkflowError("evaluation_confirmation_hash_mismatch","Question, response, and pair binding is invalid.")
    if pair.get("source_text")!=display or pair.get("translation_text")!=translation:
        raise WorkflowError("evaluation_confirmation_text_mismatch","Confirmed source and translation must exactly match the unit.")
    if (pair.get("source_text_sha256")!=_hash(display.encode()) or pair.get("translation_text_sha256")!=_hash(translation.encode())
            or response.get("source_text_sha256")!=pair.get("source_text_sha256") or response.get("translation_text_sha256")!=pair.get("translation_text_sha256")):
        raise WorkflowError("evaluation_confirmation_hash_mismatch","Response text hashes do not match the pair.")
    choices=[x for x in question.get("options",[]) if x.get("choice")==response.get("selected_choice")]
    if (len(choices)!=1 or response.get("actual_user_reply")!=response.get("selected_choice")
            or choices[0].get("proposed_annotation") is None or response.get("annotation")!=choices[0]["proposed_annotation"]):
        raise WorkflowError("evaluation_confirmation_choice_invalid","Selected option annotation does not match the response.")
    annotation=response.get("annotation")
    if (response.get("scope")!=question.get("question") or response.get("scoped_annotation_human_confirmed") is not True
            or response.get("human_reviewed") is not False or response.get("formal_workflow_imported") is not False
            or response.get("pass_eligible") is not False or response.get("evaluation_only") is not True
            or response.get("h1_frozen") is not False or response.get("professional_approval") is not False
            or not isinstance(annotation,dict) or not isinstance(annotation.get("scope"),str) or not annotation["scope"].strip()):
        raise WorkflowError("evaluation_confirmation_scope_invalid","Record must remain locally scoped and evaluation-only.")
    reconstruction_path=resolve_local_path(pair["source_reconstruction_path"],require_exists=True)
    reconstruction=load_json(reconstruction_path)
    if pair.get("source_reconstruction_sha256")!=hash_file(reconstruction_path):
        raise WorkflowError("evaluation_confirmation_hash_mismatch","Reconstruction hash does not match the pair.")
    raw_parts = reconstruction.get("raw_source_parts", [])
    block_ids=list(dict.fromkeys(s["block_id"] for s in spans))
    for block_id in block_ids:
        parts=[s for s in spans if s["block_id"]==block_id]
        if parts[0]["start"]!=0 or parts[-1]["end"]!=len(blocks[block_id]["original_text"]):
            raise WorkflowError("evaluation_confirmation_source_mismatch","Confirmation does not cover the full candidate block.")
    if len(raw_parts)!=len(block_ids) or any(raw_parts[i] != blocks[block_id] for i,block_id in enumerate(block_ids)):
        raise WorkflowError("evaluation_confirmation_source_mismatch","Reconstruction raw parts differ from the selected candidate blocks.")
    sources = [blocks[s["block_id"]].get("source", {}) for s in spans]
    if (any(x.get("source", {}).get("sha256") != reconstruction.get("source_sha256") for x in raw_parts)
            or any(x.get("sha256") != reconstruction.get("source_sha256") for x in sources)
            or any(x.get("pdf_page") != reconstruction.get("pdf_page") for x in sources)
            or reconstruction.get("source_sha256") != identity.get("source_sha256")
            or reconstruction.get("standard_id") != identity.get("standard_id")
            or reconstruction.get("edition") != identity.get("edition")):
        raise WorkflowError("evaluation_confirmation_source_mismatch","Reconstruction edition, PDF hash, or page differs from the current source blocks.")
    if reconstruction.get("reconstructed_text")!=pair.get("source_text") or reconstruction.get("reconstructed_text_sha256")!=pair.get("source_text_sha256"):
        raise WorkflowError("evaluation_confirmation_source_mismatch","Reconstruction text does not match the pair.")
    image=resolve_local_path(reconstruction["image_path"],require_exists=True)
    if (hash_file(image)!=reconstruction.get("image_sha256") or response.get("image_sha256")!=reconstruction.get("image_sha256")
            or question.get("image_path")!=reconstruction.get("image_path") or question.get("image_sha256")!=reconstruction.get("image_sha256")):
        raise WorkflowError("evaluation_confirmation_hash_mismatch","Image evidence hash is invalid.")
    return [{"role":f"confirmation_{role}_{i}","path":str(p),"sha256":hash_file(p)} for i,(role,p) in enumerate(
        (("question",qpath),("response",rpath),("pair",pair_path),("reconstruction",reconstruction_path),("image",image)))]


def _import(request_path: Path) -> int:
    req = load_workflow_request(request_path, "evaluation_units_request")
    job = validate_workflow_job(resolve_local_path(req["manifest_path"], require_exists=True))
    candidate_path = resolve_local_path(req["candidate_stage_manifest_path"], require_exists=True)
    advance_path = resolve_local_path(req["source_advance_manifest_path"], require_exists=True)
    source_raw = load_json(resolve_local_path(req["units_path"], require_exists=True))
    cited_ids = list(dict.fromkeys(s.get("block_id") for row in source_raw.get("units", []) for s in row.get("source_spans", [])))
    quality = validate_pending_review_scope(job["manifest_path"], advance_path, candidate_path, cited_ids,
        allow_controlled_test=req["allow_controlled_test"], consumer_stage="translation")
    anchor_ids = list(dict.fromkeys(row.get("anchor_block_id") for row in source_raw.get("units", [])))
    anchor_quality = validate_pending_review_scope(job["manifest_path"], advance_path, candidate_path, anchor_ids,
        allow_controlled_test=req["allow_controlled_test"], consumer_stage="translation")
    requirements = validate_evaluation_requirements_scope(req["requirements_stage_manifest_path"], job, anchor_quality, anchor_ids,
        allow_controlled_test=req["allow_controlled_test"])
    typed_requirements = {**requirements, "requirements": load_json(requirements["output_paths"]["requirements.json"])}
    units = _validate_units(source_raw, quality, typed_requirements)
    rendered = _render_outputs(units, job["manifest"], quality, requirements["stage_manifest_path"])
    out = rendered
    stage_dir = resolve_workflow_stage_directory(job, req["stage_id"])
    inputs = []
    for role, path in [("candidate_stage_manifest", candidate_path), ("source_advance_manifest", advance_path),
                       ("requirements_stage_manifest", requirements["stage_manifest_path"]),
                       ("units_input", resolve_local_path(req["units_path"], require_exists=True))]:
        inputs.append({"role": role, "path": str(path), "sha256": hash_file(path)})
    for name, path in requirements["output_paths"].items(): inputs.append({"role": f"requirements_output_{name.replace('.', '_')}", "path": str(path), "sha256": hash_file(path)})
    for unit in units:
        for confirmation_index, confirmation in enumerate(unit["scoped_confirmations"]):
            for dependency in unit["confirmation_inputs"][confirmation_index*5:(confirmation_index+1)*5]:
                dependency = dict(dependency); dependency["role"] = f"{unit['unit_id']}_confirmation_{confirmation_index}_{dependency['role']}"; inputs.append(dependency)
    candidate_stage = validate_stage(candidate_path)
    for name, path in candidate_stage["output_paths"].items(): inputs.append({"role": f"candidate_output_{name.replace('.', '_')}", "path": str(path), "sha256": hash_file(path)})
    for name in ("machine-snapshot.json", "draft-input.json"):
        path=advance_path.parent/name
        inputs.append({"role": f"advance_output_{name.replace('.', '_')}", "path": str(path), "sha256": hash_file(path)})
    record = build_workflow_stage_record(job=job, stage_id=req["stage_id"], stage_type="evaluation_units", request=req,
        inputs=inputs, outputs=[{"path": k, "sha256": _hash(v)} for k, v in sorted(out.items())])
    commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=out)
    print(json.dumps({"status":"complete","code":"imported","output_files":[*out,"stage-manifest.json"]}, ensure_ascii=False)); return 0


def _render_outputs(units: list[dict[str, Any]], identity: dict[str, Any], quality: dict[str, Any], requirements_path: Path) -> dict[str, bytes]:
    docs = {"schema_version":"1.0","units":units,"evaluation_only":True,"source_status":"source_pending_review","pass_eligible":False,"human_reviewed":False}
    source = "# Source draft\n\n> DRAFT — source remains unreviewed\n\n"
    zh = "# 中文稿\n\n> DRAFT — source and translation remain unreviewed\n\n"
    bi = "# 中英双语稿\n\n> DRAFT — source and translation remain unreviewed\n\n"
    for u in units:
        marker=f"<!-- block_id:{u['unit_id']} page:{u['source'].get('pdf_page')} -->"
        source += marker+"\n"+u["display_text"]+"\n\n"
        zh += marker+"\n"+str(u["translation"])+"\n\n"
        bi += marker+"\n"+u["display_text"]+"\n\n"+str(u["translation"])+"\n\n"
    report = {"schema_version":"1.0", **{k:identity[k] for k in ("job_id","input_identity","standard_id","edition","source_sha256")},
        "status":"complete","translation_required":True,"human_review_status":"unreviewed","review_status":"draft",
        "blocks":[{"block_id":u["unit_id"],"original_text":u["display_text"],"source":by_source(u)} for u in units],
        "missing_block_ids":[],"token_differences":[],"warnings":[{"kind":"token_check","status":"not_run"}],"input_kind":quality["input_kind"],"execution_kind":quality["execution_kind"],"test_only":quality["test_only"],
        "evaluation_only": True, "source_status": "source_pending_review", "pass_eligible": False, "human_reviewed": False,
        "requirements_stage_manifest_path": str(requirements_path)}
    return {"units.json":canonical_json(docs),"source.md":source.encode(),"zh.md":zh.encode(),"bilingual.md":bi.encode(),"translation-report.json":canonical_json(report)}


def by_source(unit: dict[str, Any]) -> dict[str, Any]:
    src = unit.get("source", {})
    return {"file": src.get("file"), "sha256": src.get("sha256"), "pdf_page": src.get("pdf_page"), "locator": f"composite:{unit['unit_id']}"}


def load_evaluation_units_stage(path: Path, *, allow_controlled_test: bool = False, allow_evaluation_only: bool = False,
                                quality_purpose: str = "ordinary_consume") -> dict[str, Any]:
    if not allow_evaluation_only: raise WorkflowError("evaluation_only_rejected", "Evaluation-only units require explicit evaluation consumer authorization.")
    stage = validate_workflow_stage(path, expected_stage_type="evaluation_units", allow_controlled_test=allow_controlled_test)
    roles = {x["role"]: Path(x["path"]) for x in stage["manifest"]["inputs"]}
    job = stage["job"]
    candidate = roles["candidate_stage_manifest"]; advance = roles["source_advance_manifest"]
    request = load_json(roles["units_input"])
    cited_ids = list(dict.fromkeys(s["block_id"] for u in request["units"] for s in u["source_spans"]))
    req_path = Path(roles["requirements_stage_manifest"])
    anchor_ids = list(dict.fromkeys(u["anchor_block_id"] for u in request["units"]))
    quality = validate_pending_review_scope(job["manifest_path"], advance, candidate, cited_ids,
        allow_controlled_test=allow_controlled_test, quality_purpose=quality_purpose, consumer_stage="translation")
    anchor_quality = validate_pending_review_scope(job["manifest_path"], advance, candidate, anchor_ids,
        allow_controlled_test=allow_controlled_test, quality_purpose=quality_purpose, consumer_stage="translation")
    requirement = validate_evaluation_requirements_scope(str(req_path), job, anchor_quality, anchor_ids, allow_controlled_test=allow_controlled_test)
    typed_requirements = {**requirement, "requirements": load_json(requirement["output_paths"]["requirements.json"])}
    units = _validate_units(request, quality, typed_requirements)
    files = _render_outputs(units, job["manifest"], quality, requirement["stage_manifest_path"])
    saved_inputs = {(x["role"], x["path"], x["sha256"]) for x in stage["manifest"]["inputs"]}
    for unit in units:
        for confirmation_index, confirmation in enumerate(unit["scoped_confirmations"]):
            for dependency in unit["confirmation_inputs"][confirmation_index*5:(confirmation_index+1)*5]:
                role = f"{unit['unit_id']}_confirmation_{confirmation_index}_{dependency['role']}"
                if (role, dependency["path"], dependency["sha256"]) not in saved_inputs:
                    raise WorkflowError("evaluation_confirmation_lineage", "Stage inputs do not bind every confirmation dependency.")
    report = load_json(stage["output_paths"]["translation-report.json"])
    if any(stage["output_paths"][n].read_bytes() != b for n,b in files.items()): raise WorkflowError("evaluation_units_recomputation_mismatch", "Evaluation unit outputs differ from current source and requirements.")
    blocks = [{"block_id":u["unit_id"],"original_text":u["display_text"],"source":by_source(u),"source_lang":u["source_lang"]} for u in units]
    translations = {u["unit_id"]:{"block_id":u["unit_id"],"translation":u["translation"],"evaluation_only":True} for u in units}
    return {"stage":stage,"report":report,"blocks":blocks,"translations":translations,"output_paths":stage["output_paths"],"test_only":report["test_only"],"input_kind":report["input_kind"],"execution_kind":report["execution_kind"],"evaluation_only":True,"source_status":"source_pending_review","pass_eligible":False,"human_reviewed":False,"requirements_stage_manifest_path":str(req_path),"units":units}


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output(); parser=argparse.ArgumentParser(); sub=parser.add_subparsers(dest="command",required=True)
    for name in ("import","validate"):
        p=sub.add_parser(name); p.add_argument("--request",required=True,type=Path)
    args=parser.parse_args(argv)
    try:
        request_path=resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd()/args.request),require_exists=True)
        if args.command == "validate":
            req=load_workflow_request(request_path,"evaluation_units_validate_request"); loaded=load_evaluation_units_stage(resolve_local_path(req["stage_manifest_path"],require_exists=True),allow_controlled_test=req["allow_controlled_test"],allow_evaluation_only=req["allow_evaluation_only"]); print(json.dumps({"status":"complete","code":"valid","unit_count":len(loaded["units"])},ensure_ascii=False)); return 0
        return _import(request_path)
    except WorkflowError as e:
        print(json.dumps({"status":"rejected","code":e.code},ensure_ascii=False)); return 3
    except (ContractError,OSError,ValueError,KeyError,TypeError):
        print(json.dumps({"status":"rejected","code":"filesystem_or_manifest_error"},ensure_ascii=False)); return 3

if __name__ == "__main__": raise SystemExit(main())
