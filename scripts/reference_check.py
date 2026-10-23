"""Match cited standards against an explicit local reference catalog."""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path
from json_io import configure_utf8_output
from requirements_draft import load_requirements_stage
from source_review import load_review_stage
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, validate_workflow_document, validate_workflow_job, validate_workflow_stage)


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _identity(review: dict[str, Any], requirements: dict[str, Any], job: dict[str, Any]) -> None:
    manifest = job["manifest"]
    expected = (manifest["job_id"], manifest["input_identity"], manifest["standard_id"], manifest["edition"], manifest["source_sha256"])
    for doc in (review["coverage_report"], requirements["requirements"]):
        actual = tuple(doc.get(key) for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256"))
        if actual != expected:
            raise WorkflowError("upstream_identity_mismatch", "Source review and requirements must belong to the registered job and exact edition.")


def _source_texts(requirements: dict[str, Any], *, allow_controlled_test: bool) -> dict[str, str]:
    stage = requirements["stage"]
    roles = {item["role"]: item["path"] for item in stage["manifest"]["inputs"]}
    task_stage = validate_workflow_stage(Path(roles["task_stage_manifest"]), expected_stage_type="requirements_export", allow_controlled_test=allow_controlled_test)
    task = load_workflow_request(task_stage["output_paths"]["task.json"], "requirements_draft_task")
    return {block["block_id"]: block["original_text"] for block in task["blocks"]}


def _analyze(req: dict[str, Any], job: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, str]]]:
    review = load_review_stage(Path(req["source_review_stage_manifest_path"]))
    requirements = load_requirements_stage(Path(req["requirements_stage_manifest_path"]), allow_controlled_test=req["allow_controlled_test"])
    _identity(review, requirements, job)
    catalog_path = resolve_local_path(req["reference_catalog_path"], require_exists=True)
    catalog = load_workflow_request(catalog_path, "reference_check_catalog")
    req_doc = requirements["requirements"]
    req_by_id = {row["requirement_id"]: row for row in req_doc["requirements"]}
    source_texts = _source_texts(requirements, allow_controlled_test=req["allow_controlled_test"])
    facts = {key: requirements[key] for key in ("input_kind", "execution_kind", "test_only", "evidence_kind")}
    if type(facts["test_only"]) is not bool or facts["evidence_kind"] not in {"actual", "test_only"}:
        raise WorkflowError("upstream_evidence_invalid", "Typed requirements loader returned invalid execution evidence facts.")
    if facts["test_only"] and facts["evidence_kind"] != "test_only":
        raise WorkflowError("upstream_evidence_invalid", "Test-only requirements must retain test_only evidence_kind.")
    reference_stage = review["manifest"]
    review_roles = {item["role"]: item["path"] for item in reference_stage["inputs"]}
    expected_inventory = load_json(resolve_local_path(review_roles["expected_inventory"], require_exists=True))
    inventory_items = expected_inventory.get("domains", {}).get("references", {}).get("items", [])
    inventory_by_id = {item["item_id"]: item for item in inventory_items}
    packages = requirements["package_candidates"]["topics"]
    package_by_requirement: dict[str, list[str]] = {}
    for package_id, members in packages.items():
        for member in members:
            package_by_requirement.setdefault(member["requirement_id"], []).append(package_id)
    review_cards = review["cards"].get("cards", [])
    entries: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    seen_inventory: set[str] = set()
    for source in catalog["references"]:
        reference_id = source["reference_id"]
        if reference_id in seen:
            raise WorkflowError("duplicate_reference_id", "The local reference catalog contains duplicate reference_id values.")
        seen.add(reference_id)
        requirement = req_by_id.get(source["requirement_id"])
        if requirement is None:
            raise WorkflowError("reference_requirement_missing", "Every catalog reference must link to a requirement from the typed requirements stage.")
        span = source["citation_span"]
        original_text = source_texts.get(span["block_id"])
        within_requirement = any(parent["block_id"] == span["block_id"] and parent["start"] <= span["start"] < span["end"] <= parent["end"] for parent in requirement.get("source_spans", []))
        if original_text is None or not within_requirement or original_text[span["start"]:span["end"]] != span["quote"]:
            raise WorkflowError("reference_span_mismatch", "Citation span must be an exact original-text slice within a source span bound to its requirement.")
        inventory_id = source.get("inventory_item_id")
        if inventory_id is not None and inventory_id not in inventory_by_id:
            raise WorkflowError("reference_inventory_item_missing", "Catalog inventory_item_id does not belong to the bound source-review reference inventory.")
        if inventory_id is not None and inventory_id in seen_inventory:
            raise WorkflowError("duplicate_inventory_item_reference", "A source-review reference inventory item must map to at most one catalog entry.")
        if inventory_id is not None:
            seen_inventory.add(inventory_id)
        edition = source["edition"]
        reason: str | None = None
        if not edition:
            reason = "edition_unknown"
        elif source["standard_id"] not in span["quote"] or edition not in span["quote"] or source["clause"] not in span["quote"]:
            reason = "citation_text_mismatch"
        elif facts["test_only"] and (facts["input_kind"] != "synthetic" or not req["allow_controlled_test"] or source["identity_kind"] != "controlled"):
            reason = "controlled_identity_mismatch"
        elif not facts["test_only"] and source["identity_kind"] != "user_provided":
            reason = "controlled_material_not_authorized"
        elif not source["file_path"] or not source["file_sha256"]:
            reason = "source_file_missing"
        else:
            try:
                material = resolve_local_path(source["file_path"], require_exists=True)
                if not material.is_file() or hash_file(material) != source["file_sha256"]:
                    reason = "source_file_hash_mismatch"
            except ContractError:
                reason = "source_file_missing"
        exact = (source["file_standard_id"] == source["standard_id"] and source["file_edition"] == edition)
        if reason is None and not exact:
            reason = "edition_or_standard_mismatch"
        status = "available_unreviewed" if reason is None else "not_assessable"
        entries.append({"reference_id": reference_id, "requirement_id": requirement["requirement_id"],
            "affected_package_ids": sorted(package_by_requirement.get(requirement["requirement_id"], [])),
            "standard_id": source["standard_id"], "edition": edition, "clause": source["clause"],
            "citation_span": span, "identity_kind": source["identity_kind"], "availability": status,
            "reason": reason, "file_sha256": source["file_sha256"] if status == "available_unreviewed" else None})
        if reason is not None:
            blocks = {s["block_id"] for s in requirement.get("source_spans", [])}
            related = [card["card_id"] for card in review_cards if blocks.intersection(card.get("affected_block_ids", []))]
            cards.append({"card_id": "REF-" + _sha(reference_id.encode())[:20], "reference_id": reference_id,
                "status": "open", "reason": reason, "standard_id": source["standard_id"], "edition": edition,
                "clause": source["clause"], "affected_requirement_ids": [requirement["requirement_id"]],
                "affected_package_ids": sorted(package_by_requirement.get(requirement["requirement_id"], [])),
                "source_locations": [span], "related_source_review_card_ids": sorted(related),
                "input_kind": facts["input_kind"], "execution_kind": facts["execution_kind"],
                "test_only": facts["test_only"], "evidence_kind": facts["evidence_kind"],
                "next_action": "Provide the exact cited edition as an explicitly authorized local source, or confirm the citation and edition."})

    catalog_inventory_ids = {item.get("inventory_item_id") for item in catalog["references"] if item.get("inventory_item_id")}
    for item_id, inventory_item in sorted(inventory_by_id.items()):
        if item_id in catalog_inventory_ids:
            continue
        block_ids = set(inventory_item.get("source", {}).get("block_ids", []))
        affected = [row for row in req_doc["requirements"] if any(span["block_id"] in block_ids for span in row.get("source_spans", []))]
        requirement_ids = sorted(row["requirement_id"] for row in affected)
        locations = [span for row in affected for span in row.get("source_spans", []) if span["block_id"] in block_ids]
        related = sorted({card["card_id"] for card in review_cards if block_ids.intersection(card.get("affected_block_ids", []))})
        card = {"card_id":"REF-"+_sha(item_id.encode())[:20], "reference_id":item_id, "status":"open",
            "reason":"reference_catalog_entry_missing", "standard_id":None, "edition":None,
            "clause":str(inventory_item.get("label", "unknown reference")), "affected_requirement_ids":requirement_ids,
            "affected_package_ids":sorted({package for rid in requirement_ids for package in package_by_requirement.get(rid, [])}),
            "source_locations":locations, "related_source_review_card_ids":related, **facts,
            "next_action":"Add this source-review reference to the local catalog and bind it to its citing requirement."}
        cards.append(card)
        entries.append({"reference_id":item_id,"requirement_id":requirement_ids[0] if len(requirement_ids)==1 else None,
            "affected_requirement_ids":requirement_ids,"affected_package_ids":card["affected_package_ids"],
            "standard_id":None,"edition":None,"clause":card["clause"],"citation_span":None,
            "identity_kind":None,"availability":"not_assessable","reason":"reference_catalog_entry_missing","file_sha256":None})

    history: dict[str, Any] = {"status":"not_provided", "original_item_count":None,
        "missing_from_catalog":[], "not_in_original_list":[]}
    if req.get("historical_reference_list_path"):
        history_path = resolve_local_path(req["historical_reference_list_path"], require_exists=True)
        history_doc = load_workflow_request(history_path, "reference_check_history")
        actual_rows = [(x["standard_id"], x["edition"], x["clause"]) for x in catalog["references"]]
        expected_rows = [(x["standard_id"], x["edition"], x["clause"]) for x in history_doc["items"]]
        actual_counts, expected_counts = Counter(actual_rows), Counter(expected_rows)
        missing = [key for key, count in (expected_counts-actual_counts).items() for _ in range(count)]
        extra = [key for key, count in (actual_counts-expected_counts).items() for _ in range(count)]
        history = {"status":"compared", "original_item_count": len(history_doc["items"]), "catalog_item_count": len(catalog["references"]),
            "missing_from_catalog": [dict(standard_id=a, edition=b, clause=c) for a,b,c in sorted(missing)],
            "not_in_original_list": [dict(standard_id=a, edition=b, clause=c) for a,b,c in sorted(extra)]}

    available = bool(entries) and not cards and all(x["availability"] == "available_unreviewed" for x in entries)
    manifest = job["manifest"]
    report = {"schema_version":"1.0", "job_id":manifest["job_id"], "input_identity":manifest["input_identity"],
        "standard_id":manifest["standard_id"], "edition":manifest["edition"], "source_sha256":manifest["source_sha256"],
        "status":"available_unreviewed" if available else "unresolved", "references":entries, "history_comparison":history,
        "allow_controlled_test":req["allow_controlled_test"], **facts}
    cards_doc = {"schema_version":"1.0", "status":"open" if cards else "none", **facts, "cards":cards}
    try:
        validate_workflow_document(report, "reference_check_report")
    except WorkflowError as error:
        raise WorkflowError("reference_report_schema_invalid", "Computed reference report does not match its schema 1.0.") from error
    try:
        validate_workflow_document(cards_doc, "reference_check_cards")
    except WorkflowError as error:
        raise WorkflowError("reference_cards_schema_invalid", "Computed reference cards do not match their schema 1.0.") from error
    review_path=resolve_local_path(req["source_review_stage_manifest_path"], require_exists=True)
    requirements_path=resolve_local_path(req["requirements_stage_manifest_path"], require_exists=True)
    inputs = [{"role":"source_review_stage_manifest", "path":str(review_path), "sha256":hash_file(review_path)},
        {"role":"requirements_stage_manifest", "path":str(requirements_path), "sha256":hash_file(requirements_path)},
        {"role":"reference_catalog", "path":str(catalog_path), "sha256":hash_file(catalog_path)}]
    if req.get("historical_reference_list_path"):
        p=Path(req["historical_reference_list_path"]); inputs.append({"role":"historical_reference_list", "path":str(p), "sha256":hash_file(p)})
    return report, cards_doc, inputs


def _check(request_path: Path) -> int:
    req = load_workflow_request(request_path, "reference_check_request")
    for field in ("manifest_path", "source_review_stage_manifest_path", "requirements_stage_manifest_path", "reference_catalog_path", "historical_reference_list_path"):
        if field in req:
            req[field] = str(resolve_local_path(req[field], require_exists=True))
    job = validate_workflow_job(Path(req["manifest_path"]))
    report, cards, inputs = _analyze(req, job)
    out = {"reference-report.json":canonical_json(report), "cards.json":canonical_json(cards)}
    from workflow_contract import resolve_workflow_stage_directory
    stage_dir = resolve_workflow_stage_directory(job, req["stage_id"])
    record = build_workflow_stage_record(job=job, stage_id=req["stage_id"], stage_type="reference_check", request=req,
        inputs=inputs, outputs=[{"path":n,"sha256":_sha(b)} for n,b in sorted(out.items())])
    created=commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=out)
    print(json.dumps({"status":"complete","code":"checked" if created else "idempotent","output_files":[*out,"stage-manifest.json"],"next_steps":[] if report["status"]=="available_unreviewed" else ["Resolve each open reference card before using the cited requirement as assessable."]},ensure_ascii=False,sort_keys=True))
    return 0


def load_reference_stage(stage_manifest_path: Path, *, allow_controlled_test: bool = False) -> dict[str, Any]:
    """Typed consumer: validate lineage and recompute the committed reference report."""
    stage=validate_workflow_stage(stage_manifest_path, expected_stage_type="reference_check", allow_controlled_test=True)
    roles={item["role"]:item["path"] for item in stage["manifest"]["inputs"]}
    job=validate_workflow_job(Path(stage_manifest_path).resolve(strict=True).parent.parent.parent/"manifest.json")
    saved_report=load_json(stage["output_paths"]["reference-report.json"])
    stage_allow_controlled_test=saved_report.get("allow_controlled_test")
    if type(stage_allow_controlled_test) is not bool:
        raise WorkflowError("reference_report_evidence_invalid","Committed reference report is missing its original controlled-test policy.")
    req={"schema_version":"1.0","manifest_path":str(job["manifest_path"]),"stage_id":stage["manifest"]["stage_id"],
        "source_review_stage_manifest_path":roles["source_review_stage_manifest"],"requirements_stage_manifest_path":roles["requirements_stage_manifest"],
        "reference_catalog_path":roles["reference_catalog"],"allow_controlled_test":stage_allow_controlled_test}
    if "historical_reference_list" in roles: req["historical_reference_list_path"]=roles["historical_reference_list"]
    if _sha(canonical_json(req)) != stage["manifest"]["request_sha256"]:
        raise WorkflowError("reference_request_mismatch","Reference stage request no longer matches its committed identity.")
    report,cards,inputs=_analyze(req,job)
    if inputs != stage["manifest"]["inputs"]:
        raise WorkflowError("reference_input_set_mismatch","Reference check input set changed after commit.")
    outputs=stage["output_paths"]
    if outputs["reference-report.json"].read_bytes()!=canonical_json(report) or outputs["cards.json"].read_bytes()!=canonical_json(cards):
        raise WorkflowError("reference_recomputation_mismatch","Committed reference outputs differ from recomputed typed upstream evidence.")
    if report["test_only"] and not allow_controlled_test:
        raise WorkflowError("test_only_evidence_forbidden","Synthetic or controlled reference evidence requires explicit consumer authorization.")
    package_ids=sorted({package for ref in report["references"] for package in ref.get("affected_package_ids", [])})
    return {"stage":stage,"reference_report":report,"cards":cards,"open_cards":cards["cards"],"affected_package_ids":package_ids,
        "input_kind":report["input_kind"],"execution_kind":report["execution_kind"],"test_only":report["test_only"],"evidence_kind":report["evidence_kind"]}


def main(argv: list[str] | None=None) -> int:
    configure_utf8_output(); parser=argparse.ArgumentParser(description=__doc__); sub=parser.add_subparsers(dest="command",required=True)
    check=sub.add_parser("check"); check.add_argument("--request",required=True,type=Path); args=parser.parse_args(argv)
    try:
        path=resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd()/args.request),require_exists=True)
        return _check(path)
    except (WorkflowError,ContractError) as e:
        status="conflict" if e.code in {"stage_conflict","stage_input_changed","reference_input_set_mismatch","reference_recomputation_mismatch"} else "blocked" if e.code in {"controlled_test_forbidden","block_not_ready"} else "rejected"
        print(json.dumps({"status":status,"code":e.code,"output_files":[],"next_steps":[]},ensure_ascii=False,sort_keys=True))
        return {"complete":0,"blocked":2,"rejected":3,"conflict":4}[status]
    except (OSError,ValueError,KeyError,TypeError):
        print(json.dumps({"status":"rejected","code":"filesystem_or_manifest_error","output_files":[],"next_steps":[]},ensure_ascii=False,sort_keys=True)); return 3

if __name__=="__main__": raise SystemExit(main())
