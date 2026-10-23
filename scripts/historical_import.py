"""Import historical batch facts without converting counts into review records."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, resolve_local_path
from json_io import configure_utf8_output
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_workflow_document,
    validate_workflow_job)


OUTPUT_NAMES = ("batch-acceptance.json", "status-map.json", "unresolved.json")


def _sha(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


def _response(status: str, code: str, output_files: list[str] | None = None,
              message: str | None = None) -> int:
    exit_code = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}[status]
    print(json.dumps({"status": status, "code": code, "output_files": output_files or [],
                      "next_steps": [] if status == "complete" else [message or "Resolve the listed historical evidence gaps and retry with a new stage_id."]},
                     ensure_ascii=False, sort_keys=True))
    return exit_code


def _evidence(raw: Any, role: str, inputs: list[dict[str, str]], missing: list[dict[str, str]]) -> dict[str, str] | None:
    if not isinstance(raw, dict) or set(raw) != {"path", "sha256"}:
        return None
    path_text, digest = raw["path"], raw["sha256"]
    if not isinstance(path_text, str) or not isinstance(digest, str):
        return None
    path = resolve_local_path(path_text, require_exists=False)
    if not path.is_file() or hash_file(path) != digest:
        reference = {"path": str(path), "sha256": digest}
        if reference not in missing:
            missing.append(reference)
        return None
    if not any(item["path"] == str(path) and item["sha256"] == digest for item in inputs):
        inputs.append({"role": role, "path": str(path), "sha256": digest})
    return {"path": str(path), "sha256": digest}


def _status_record(record: dict[str, Any], role: str, inputs: list[dict[str, str]],
                   missing: list[dict[str, str]], evidence_gaps: list[str]) -> dict[str, Any]:
    evidence: list[dict[str, str]] = []
    declared_evidence = record.get("evidence", [])
    for index, item in enumerate(declared_evidence):
        verified = _evidence(item, f"{role}_evidence_{index + 1}", inputs, missing)
        if verified is not None:
            evidence.append(verified)
    claimed = record["status"]
    status = claimed
    if claimed in {"accepted", "passed", "signed"} and (not evidence or len(evidence) != len(declared_evidence)):
        evidence_gaps.append(f"{role}:positive_status_without_verified_evidence")
        status = {"accepted": "pending", "passed": "pending", "signed": "not_signed"}[claimed]
    return {"claimed_status": claimed, "status": status, "evidence": evidence}


def _run(request_path: Path) -> int:
    request = load_workflow_request(request_path, "historical_import_request")
    job = validate_workflow_job(Path(request["manifest_path"]))
    registered = job["manifest"]
    batch_path = resolve_local_path(request["batch_path"], require_exists=True)
    mapping_path = resolve_local_path(request["mapping_path"], require_exists=True)
    batch = load_workflow_request(batch_path, "historical_batch")
    mapping = load_workflow_request(mapping_path, "historical_mapping")
    fact_ids = [fact["fact_id"] for fact in batch["open_facts"]]
    if len(fact_ids) != len(set(fact_ids)):
        raise WorkflowError(
            "duplicate_fact_id",
            "Historical open facts must have unique fact_id values before mappings can be applied.",
        )
    if (request["source_sha256"] != registered.get("source_sha256")
            or batch.get("source_sha256") != registered.get("source_sha256")
            or batch["source_evidence"].get("sha256") != registered.get("source_sha256")):
        raise WorkflowError("source_identity_mismatch", "Historical batch source SHA must equal the registered PDF source SHA.")
    for field in ("standard_id", "edition"):
        if batch.get(field) != registered.get(field):
            raise WorkflowError("source_identity_mismatch", "Historical batch standard identity differs from the ready registration.")
    if mapping.get("batch_id") != batch.get("batch_id"):
        raise WorkflowError("mapping_batch_mismatch", "Historical mapping must name the imported batch.")

    inputs: list[dict[str, str]] = [
        {"role": "request", "path": str(request_path), "sha256": hash_file(request_path)},
        {"role": "batch", "path": str(batch_path), "sha256": hash_file(batch_path)},
        {"role": "mapping", "path": str(mapping_path), "sha256": hash_file(mapping_path)},
    ]
    missing: list[dict[str, str]] = []
    evidence_gaps: list[str] = []
    source_evidence = _evidence(batch["source_evidence"], "historical_source_evidence", inputs, missing)
    missing_before_acceptance = len(missing)
    acceptance_evidence = _status_record(batch["batch_acceptance"], "batch_acceptance", inputs, missing, evidence_gaps)
    machine = _status_record(batch["machine_check"], "machine_check", inputs, missing, evidence_gaps)
    professional = _status_record(batch["professional_review"], "professional_review", inputs, missing, evidence_gaps)
    if source_evidence is None:
        acceptance_status = "pending"
    else:
        acceptance_status = acceptance_evidence["status"]
    if len(missing) > missing_before_acceptance:
        acceptance_status = "pending"

    map_by_id: dict[str, list[dict[str, Any]]] = {}
    conflicts: list[str] = []
    for item in mapping["open_fact_mappings"]:
        fact_id = item["fact_id"]
        map_by_id.setdefault(fact_id, []).append(item)
    known_ids = {item["fact_id"] for item in batch["open_facts"]}
    conflicts.extend(f"unknown_fact:{fact_id}" for fact_id in sorted(map_by_id.keys() - known_ids))
    open_facts: list[dict[str, Any]] = []
    unresolved_facts: list[str] = []
    for fact in batch["open_facts"]:
        fact_id = fact["fact_id"]
        original = _evidence(fact["evidence"], f"open_fact_{fact_id}_source", inputs, missing)
        maps = map_by_id.get(fact_id, [])
        state, follow_up = "unmapped", []
        if len(maps) > 1:
            conflicts.append(f"duplicate_fact_mapping:{fact_id}")
        elif len(maps) == 1:
            candidate = maps[0]
            verified_follow_up = []
            for index, reference in enumerate(candidate["follow_up_evidence"]):
                verified = _evidence(reference, f"open_fact_{fact_id}_follow_up_{index + 1}", inputs, missing)
                if verified is not None:
                    verified_follow_up.append(verified)
            if candidate["disposition"] == "resolved_by_follow_up" and not verified_follow_up:
                conflicts.append(f"resolution_without_verified_evidence:{fact_id}")
            elif original is None:
                conflicts.append(f"original_evidence_missing:{fact_id}")
            else:
                state, follow_up = candidate["disposition"], verified_follow_up
        if state in {"unmapped", "retain_open"}:
            unresolved_facts.append(fact_id)
        open_facts.append({"fact_id": fact_id, "text": fact["text"], "original_evidence": original,
                           "mapping_status": state, "follow_up_evidence": follow_up})

    test_only = request["evidence_kind"] == "test_only"
    acceptance = {"schema_version": "1.0", "batch_id": batch["batch_id"],
        "source_sha256": registered["source_sha256"], "input_kind": request["input_kind"],
        "evidence_kind": request["evidence_kind"], "test_only": test_only,
        "claimed_status": acceptance_evidence["claimed_status"], "status": acceptance_status, "counts": batch["counts"],
        "evidence": [item for item in [source_evidence, *acceptance_evidence["evidence"]] if item is not None]}
    provenance = {"source_sha256": registered["source_sha256"], "input_kind": request["input_kind"],
        "evidence_kind": request["evidence_kind"], "test_only": test_only}
    status_map = {"schema_version": "1.0", "batch_id": batch["batch_id"], **provenance,
        "machine_check": machine, "open_facts": open_facts, "professional_review": professional}
    unresolved = {"schema_version": "1.0", "batch_id": batch["batch_id"], **provenance,
        "unresolved_facts": unresolved_facts, "mapping_conflicts": sorted(set(conflicts)),
        "evidence_gaps": sorted(set(evidence_gaps)), "missing_evidence": missing}
    validate_workflow_document(acceptance, "historical_batch_acceptance")
    validate_workflow_document(status_map, "historical_status_map")
    validate_workflow_document(unresolved, "historical_unresolved")

    output_bytes = {"batch-acceptance.json": canonical_json(acceptance),
        "status-map.json": canonical_json(status_map), "unresolved.json": canonical_json(unresolved)}
    output_declarations = [{"path": name, "sha256": _sha(contents)} for name, contents in sorted(output_bytes.items())]
    stage_dir = resolve_workflow_stage_directory(job, request["stage_id"])
    record = build_workflow_stage_record(job=job, stage_id=request["stage_id"], stage_type="historical_import",
        request=request, inputs=inputs, outputs=output_declarations)
    created = commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=output_bytes)
    files = [*OUTPUT_NAMES, "stage-manifest.json"]
    if acceptance_status != "accepted" or conflicts or evidence_gaps or missing:
        return _response("blocked", "idempotent" if not created else "historical_evidence_unresolved", files)
    return _response("complete", "imported" if created else "idempotent", files)


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description="Import a mapped historical batch without fabricating review records.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    command = subparsers.add_parser("import")
    command.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        request_path = resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd() / args.request), require_exists=True)
        return _run(request_path)
    except WorkflowError as error:
        if error.code in {"stage_conflict", "stage_input_changed", "mapping_batch_mismatch"}:
            return _response("conflict", error.code, message=str(error))
        if error.code in {"controlled_test_forbidden"}:
            return _response("blocked", error.code, message=str(error))
        return _response("rejected", error.code, message=str(error))
    except ContractError as error:
        return _response("rejected", error.code, message=str(error))
    except (OSError, ValueError, KeyError, TypeError):
        return _response("rejected", "filesystem_or_manifest_error")


if __name__ == "__main__":
    raise SystemExit(main())
