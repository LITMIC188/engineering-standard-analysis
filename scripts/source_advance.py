"""Route verified ordinary source blocks into a draft-only consumer boundary."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path, sha256_bytes, validate_job_manifest
from json_io import configure_utf8_output
from source_contract import (
    artifact_inputs,
    request_sha256,
    resolve_stage_directory,
    stage_manifest_sha256,
    validate_stage,
    verify_existing_stage,
    verify_stage_inputs,
    write_new_file,
)
from source_review import load_review_stage


EXIT_CODES = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}
ADVANCE_FIELDS = {"schema_version", "manifest_path", "stage_id", "candidate_stage_manifest_path", "review_stage_manifest_path", "allow_controlled_test"}
VALIDATE_FIELDS = {"schema_version", "manifest_path", "stage_manifest_path"}
GLOBAL_CARDS = {"candidate_page_missing"}
OUTPUTS = ("machine-snapshot.json", "draft-input.json")


def _response(status: str, code: str, *, output_files: list[str] | None = None,
              ready_for_draft: list[str] | None = None, message: str | None = None) -> int:
    payload: dict[str, Any] = {"status": status, "code": code, "output_files": output_files or [],
                               "ready_for_draft": ready_for_draft or [],
                               "next_steps": [] if status == "complete" else [message or "Inspect the committed source evidence and retry with a new stage_id."]}
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return EXIT_CODES[status]


def _request(path: Path, fields: set[str]) -> dict[str, Any]:
    value = load_json(path)
    if set(value) != fields:
        raise ContractError("invalid_request_fields", "Request fields do not match the source_advance schema 1.0.")
    if value.get("schema_version") != "1.0":
        raise ContractError("unsupported_schema_version", "Request schema_version must be '1.0'.")
    for key in fields - {"schema_version", "allow_controlled_test"}:
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ContractError("invalid_request", f"{key} must be a non-empty string.")
    if "allow_controlled_test" in fields and not isinstance(value.get("allow_controlled_test"), bool):
        raise ContractError("invalid_request", "allow_controlled_test must be a boolean.")
    return value


def _same_identity(value: dict[str, Any], job: dict[str, Any]) -> bool:
    return all(value.get(key) == job.get(key) for key in ("job_id", "input_identity", "standard_id", "edition")) and value.get("source_sha256") == job.get("source_sha256")


def _dependency_hashes(candidate_manifest_path: Path, review_manifest_path: Path) -> dict[str, str]:
    dependencies = {"candidate_stage_manifest": hash_file(candidate_manifest_path),
                    "review_stage_manifest": hash_file(review_manifest_path)}
    candidate = validate_stage(candidate_manifest_path)
    review = validate_stage(review_manifest_path, expected_stage_type="source_review")
    for name, path in candidate["output_paths"].items():
        dependencies[f"candidate:{name}"] = hash_file(path)
    for name, path in review["output_paths"].items():
        dependencies[f"review:{name}"] = hash_file(path)
    roles = {item.get("role"): item.get("path") for item in review["manifest"].get("inputs", []) if isinstance(item, dict)}
    for role in ("expected_inventory", "risk_map"):
        path = roles.get(role)
        if isinstance(path, str):
            dependencies[f"review-bound:{role}"] = hash_file(resolve_local_path(path, require_exists=True))
    return dict(sorted(dependencies.items()))


def _review_context(manifest_path: Path, candidate_manifest_path: Path, review_manifest_path: Path,
                    job: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Path], list[dict[str, Any]]]:
    candidate_path = resolve_local_path(str(candidate_manifest_path), require_exists=True)
    review_path = resolve_local_path(str(review_manifest_path), require_exists=True)
    from source_review import _validate_candidate
    candidates, candidate_outputs, candidate_record = _validate_candidate(candidate_path, job)
    candidate_stage = {"manifest": candidate_record, "output_paths": candidate_outputs}
    candidate_source = candidates.get("source", {})
    if (not all(candidates.get(key) == job.get(key) for key in ("job_id", "input_identity", "standard_id", "edition"))
            or not isinstance(candidate_source, dict) or candidate_source.get("sha256") != job.get("source_sha256")
            or candidate_record.get("job_id") != job.get("job_id") or candidate_record.get("input_identity") != job.get("input_identity")
            or candidate_record.get("source_sha256") != job.get("source_sha256")):
        raise ContractError("candidate_identity_mismatch", "Candidate identity does not match the registered standard version and source.")
    candidates["stage_id"] = candidate_record.get("stage_id")
    candidate_contexts = [candidates]
    review = load_review_stage(review_path)
    review_record = review["manifest"]
    if not _same_identity(review["coverage_report"], job) or review_record.get("job_id") != job.get("job_id") or review_record.get("input_identity") != job.get("input_identity") or review_record.get("source_sha256") != job.get("source_sha256"):
        raise ContractError("review_identity_mismatch", "Review identity does not match the registered standard version and source.")
    roles = {item.get("role"): item.get("path") for item in review_record.get("inputs", []) if isinstance(item, dict)}
    bound_candidate = roles.get("candidate_stage_manifest")
    if not isinstance(bound_candidate, str) or resolve_local_path(bound_candidate, require_exists=True) != candidate_path:
        raise ContractError("review_candidate_mismatch", "The review stage is not bound to the requested candidate stage.")
    if "expected_inventory" not in roles:
        raise ContractError("review_inputs_missing", "Review stage does not bind its expected inventory.")
    second_manifest = roles.get("second_candidate_stage_manifest")
    if isinstance(second_manifest, str):
        second_path = resolve_local_path(second_manifest, require_exists=True)
        secondary, second_outputs, second_record = _validate_candidate(second_path, job)
        second_stage = {"manifest": second_record, "output_paths": second_outputs}
        second_record = second_stage["manifest"]
        second_outputs = second_stage["output_paths"]
        if second_record.get("stage_type") not in {"source_text", "source_ocr", "source_revision"} or "candidates.json" not in second_outputs:
            raise ContractError("wrong_candidate_stage", "Second reviewed candidate must be a committed source_text, source_ocr or source_revision stage.")
        secondary_source = secondary.get("source", {})
        if (not all(secondary.get(key) == job.get(key) for key in ("job_id", "input_identity", "standard_id", "edition"))
                or not isinstance(secondary_source, dict) or secondary_source.get("sha256") != job.get("source_sha256")
                or second_record.get("job_id") != job.get("job_id") or second_record.get("input_identity") != job.get("input_identity")
                or second_record.get("source_sha256") != job.get("source_sha256")):
            raise ContractError("candidate_identity_mismatch", "Second candidate identity does not match the registered standard version and source.")
        secondary["stage_id"] = second_record.get("stage_id")
        candidate_contexts.append(secondary)
    inventory = load_json(resolve_local_path(str(roles["expected_inventory"]), require_exists=True))
    if not _same_identity(inventory, job):
        raise ContractError("expected_inventory_identity_mismatch", "Expected inventory does not match the registered source identity.")
    risk_map: dict[str, Any] | None = None
    if "risk_map" in roles:
        risk_map = load_json(resolve_local_path(str(roles["risk_map"]), require_exists=True))
        if risk_map.get("schema_version") != "1.0" or risk_map.get("source_sha256") != job.get("source_sha256") or not isinstance(risk_map.get("blocks"), list):
            raise ContractError("risk_map_invalid", "Bound risk map has an invalid schema or source identity.")
    return candidates, inventory, review, risk_map or {"blocks": []}, candidate_stage["output_paths"], candidate_contexts


def _source_scope(candidate: dict[str, Any], inventory: dict[str, Any]) -> tuple[set[str], set[str]]:
    block_ids = {block["block_id"] for block in candidate.get("blocks", []) if isinstance(block, dict) and isinstance(block.get("block_id"), str)}
    domains = inventory.get("domains", {})
    allowed: set[str] = set()
    pages_record = domains.get("pages") if isinstance(domains, dict) else None
    if isinstance(pages_record, dict) and pages_record.get("status") == "candidate":
        for item in pages_record.get("items", []):
            if not isinstance(item, dict) or item.get("status") != "candidate":
                continue
            source = item.get("source", {})
            locations: list[Any] = [source]
            if isinstance(source, dict) and isinstance(source.get("spans"), list):
                locations = source["spans"]
            for location in locations:
                if isinstance(location, dict):
                    allowed.update(block_id for block_id in location.get("block_ids", []) if isinstance(block_id, str))
                    page_number = location.get("pdf_page")
                    if isinstance(page_number, int):
                        allowed.update(block_id for block_id, source_page in
                                       ((block["block_id"], block.get("source", {}).get("pdf_page"))
                                        for block in candidate.get("blocks", []) if isinstance(block, dict))
                                       if source_page == page_number)
    return block_ids, allowed & block_ids


def _decision(job: dict[str, Any], candidates: dict[str, Any], inventory: dict[str, Any], review: dict[str, Any],
              risk_map: dict[str, Any], dependencies: dict[str, str], candidate_contexts: list[dict[str, Any]],
              *, allow_controlled_test: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    all_blocks, in_scope = _source_scope(candidates, inventory)
    block_pages = {block["block_id"]: block.get("source", {}).get("pdf_page") for block in candidates.get("blocks", []) if isinstance(block, dict)}
    blocked: dict[str, list[dict[str, str]]] = {block_id: [] for block_id in all_blocks}
    global_reasons: list[dict[str, str]] = []

    def block(reason: str, code: str, ids: set[str]) -> None:
        if ids:
            for block_id in ids:
                if block_id in blocked:
                    blocked[block_id].append({"code": code, "reason": reason})
                else:
                    global_reasons.append({"code": "unmapped_review_scope", "reason": reason})
        else:
            global_reasons.append({"code": code, "reason": reason})

    input_kinds = {item.get("input_kind") for item in candidate_contexts}
    input_kind = candidates.get("input_kind")
    if len(input_kinds) != 1 or input_kind not in {"synthetic", "user_provided"}:
        block("Candidate input kind is missing or invalid.", "input_kind_unknown", set())
    executions = {item.get("producer", {}).get("execution_kind") for item in candidate_contexts
                  if isinstance(item.get("producer"), dict)}
    execution = "controlled_test" if "controlled_test" in executions else (
        "actual_local" if executions == {"actual_local"} else None)
    if input_kind == "user_provided" and "controlled_test" in executions:
        block("A user-provided source context cannot include any controlled_test candidate.", "controlled_test_forbidden", set())
    if execution == "controlled_test":
        if candidates.get("input_kind") != "synthetic" or not allow_controlled_test:
            block("Controlled test candidates require synthetic input and explicit test-draft consumption.", "controlled_test_not_authorized", set())
    elif execution != "actual_local":
        block("Candidate execution evidence is not a verified local run.", "execution_evidence_unknown", set())

    page_records = candidates.get("pages", [])
    registered_pages = job.get("physical_pages")
    page_by_number = {page.get("pdf_page"): page for page in page_records if isinstance(page, dict)}
    if not isinstance(registered_pages, int) or set(page_by_number) != set(range(1, registered_pages + 1)):
        block("Candidate package page coverage is incomplete or ambiguous for this standard source.", "candidate_pages_incomplete", set())
    page_review = review.get("page_review", {})
    resolved_pages = set(page_review.get("resolved_pages", []))
    for page_number, page in page_by_number.items():
        agent_resolved = (page_number in resolved_pages and page.get("text_status") == "low_confidence"
                          and set(page.get("warnings", [])) == {"below_minimum_confidence"})
        if not agent_resolved and (page.get("text_status") not in {"extracted", "ocr_candidate"} or page.get("warnings")):
            page_blocks = {block_id for block_id, number in block_pages.items() if number == page_number}
            block(f"Physical page {page_number} has unresolved source or layout evidence.", "page_evidence_unavailable", page_blocks)

    editorial_ids = set(page_review.get("blocked_block_ids", []))
    if editorial_ids:
        block("Agent layout or unresolved text remains a separate overlay, not approved source text.",
              "agent_editorial_overlay_pending", editorial_ids)

    risk_tiers: dict[str, set[str]] = {}
    for item in risk_map.get("blocks", []):
        if isinstance(item, dict) and isinstance(item.get("block_id"), str):
            risk_tiers.setdefault(item["block_id"], set()).add(str(item.get("risk_tier", "unknown")))
    for block_id in all_blocks:
        tiers = risk_tiers.get(block_id, {"unknown"})
        if tiers != {"ordinary"}:
            block("Risk is unknown or routed to safety/engineering review.", "risk_not_ordinary", {block_id})
        if block_id not in in_scope:
            block("Block is outside the positively declared and aligned expected page scope.", "outside_expected_scope", {block_id})

    cards_doc = review["cards"]
    for card in cards_doc.get("cards", []):
        if not isinstance(card, dict) or card.get("status") != "open":
            continue
        referenced_ids = set(card.get("affected_block_ids", []))
        page_locations: set[int] = set()
        for location in card.get("source_locations", []):
            if isinstance(location, dict):
                referenced_ids.update(location.get("block_ids", []))
                page_no = location.get("pdf_page")
                if isinstance(page_no, int):
                    page_locations.add(page_no)
        category = str(card.get("category", "open_review_card"))
        affected = referenced_ids & all_blocks
        unknown_ids = referenced_ids - all_blocks
        if not affected and (unknown_ids or page_locations):
            affected = {block_id for block_id, number in block_pages.items() if number in page_locations}
        if category in GLOBAL_CARDS or not affected:
            block(f"Open review card {card.get('card_id')} ({category}) leaves global source scope unresolved.",
                  "global_open_review_card", set())
        else:
            block(f"Open review card {card.get('card_id')} ({category}) affects this block scope.", "open_review_card", affected)

    for domain, record in inventory.get("domains", {}).items():
        if domain != "pages" and isinstance(record, dict) and record.get("status") == "empty" and not record.get("items"):
            continue

    if not in_scope:
        block("No source blocks are positively covered by the review-bound expected page inventory.", "no_positive_coverage_scope", set())
    if global_reasons:
        for block_id in all_blocks:
            blocked[block_id].extend(global_reasons)
    releasable = sorted(block_id for block_id in in_scope if not blocked[block_id])
    blocked_ids = sorted(all_blocks - set(releasable))
    if releasable and blocked_ids:
        validation = "partial"
    elif releasable:
        validation = "pass"
    else:
        validation = "blocked"
    reasons = [{"block_id": block_id, **item} for block_id in sorted(blocked) for item in blocked[block_id]]
    snapshot = {"schema_version": "1.0", "stage_type": "source_advance", "job_id": job["job_id"],
        "input_identity": job["input_identity"], "standard_id": job["standard_id"], "edition": job["edition"],
        "source_sha256": job["source_sha256"], "machine_validation": validation,
        "dependency_sha256": dependencies,
        "human_review_status": "unreviewed", "review_status": "draft", "source_complete": False,
        "candidate_stage_id": candidates.get("stage_id", ""), "review_stage_id": review["manifest"].get("stage_id", ""),
        "input_kind": candidates.get("input_kind"), "execution_kind": execution,
        "allow_controlled_test": allow_controlled_test,
        "releasable_block_ids": releasable, "blocked_block_ids": blocked_ids, "block_reasons": reasons,
        "global_blockers": global_reasons}
    draft = {"schema_version": "1.0", "job_id": job["job_id"], "input_identity": job["input_identity"],
        "standard_id": job["standard_id"], "edition": job["edition"], "source_sha256": job["source_sha256"],
        "ready_for_draft": releasable, "input_kind": candidates.get("input_kind"), "execution_kind": execution,
        "dependency_sha256": dependencies,
        "test_only": execution == "controlled_test", "allow_controlled_test": allow_controlled_test,
        "human_review_status": "unreviewed", "review_status": "draft",
        "source_complete": False}
    return snapshot, draft


def _advance(request_path: Path) -> int:
    request = _request(request_path, ADVANCE_FIELDS)
    manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
    registration = validate_job_manifest(manifest_path)
    job = registration["manifest"]
    target = resolve_stage_directory(job, request["stage_id"])
    candidate_path = resolve_local_path(request["candidate_stage_manifest_path"], require_exists=True)
    review_path = resolve_local_path(request["review_stage_manifest_path"], require_exists=True)
    from quality_control import assert_accepted_source_candidate
    assert_accepted_source_candidate(manifest_path, candidate_path)
    normalized = {**request, "manifest_path": str(manifest_path), "candidate_stage_manifest_path": str(candidate_path),
                  "review_stage_manifest_path": str(review_path)}
    request_hash = request_sha256(normalized)
    if target.exists():
        _, outputs = verify_existing_stage(target, request_hash)
        saved_snapshot, saved_draft = _recompute_committed(manifest_path, target / "stage-manifest.json", job,
                                                           expected_request_hash=request_hash)
        machine_state = saved_snapshot["machine_validation"]
        response_status = "complete" if machine_state in {"pass", "partial"} else "blocked"
        response_code = "idempotent" if machine_state == "pass" else f"idempotent_{machine_state}"
        return _response(response_status, response_code, output_files=sorted([*outputs, "stage-manifest.json"]),
                         ready_for_draft=saved_draft.get("ready_for_draft", []))
    candidates, inventory, review, risk_map, candidate_outputs, candidate_contexts = _review_context(manifest_path, candidate_path, review_path, job)
    dependencies = _dependency_hashes(candidate_path, review_path)
    snapshot, draft = _decision(job, candidates, inventory, review, risk_map, dependencies, candidate_contexts,
                                allow_controlled_test=request["allow_controlled_test"])
    inputs = artifact_inputs(manifest_path, registration)
    inputs.extend([{"role": "candidate_stage_manifest", "path": str(candidate_path), "sha256": hash_file(candidate_path)},
                   {"role": "review_stage_manifest", "path": str(review_path), "sha256": hash_file(review_path)}])
    for name, path in sorted(candidate_outputs.items()):
        inputs.append({"role": f"candidate:{name}", "path": str(path), "sha256": hash_file(path)})
    review_validation = validate_stage(review_path, expected_stage_type="source_review")
    for name, path in sorted(review_validation["output_paths"].items()):
        inputs.append({"role": f"review:{name}", "path": str(path), "sha256": hash_file(path)})
    if review["manifest"].get("inputs"):
        for item in review["manifest"]["inputs"]:
            if item.get("role") in {"expected_inventory", "risk_map"}:
                inputs.append({"role": f"review-bound:{item['role']}", "path": item["path"], "sha256": item["sha256"]})
    files = {"machine-snapshot.json": canonical_json(snapshot), "draft-input.json": canonical_json(draft)}
    verify_stage_inputs({"manifest_path": str(manifest_path), "manifest": job}, inputs)
    output_records = [{"path": name, "sha256": sha256_bytes(data)} for name, data in sorted(files.items())]
    record: dict[str, Any] = {"schema_version": "1.0", "stage_type": "source_advance", "job_id": job["job_id"],
        "input_identity": job["input_identity"], "stage_id": request["stage_id"], "source_sha256": job["source_sha256"],
        "request_sha256": request_hash, "inputs": inputs, "status": "complete", "outputs": output_records}
    record["manifest_sha256"] = stage_manifest_sha256(record)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir()
    try:
        for name, data in files.items():
            write_new_file(target / name, data)
        write_new_file(target / "stage-manifest.json", canonical_json(record))
    except (OSError, ContractError) as error:
        raise ContractError("stage_commit_failed", "Advance commit was incomplete; preserve it and retry with a new stage_id.") from error
    status = "complete" if snapshot["machine_validation"] in {"pass", "partial"} else "blocked"
    code = "complete" if snapshot["machine_validation"] == "pass" else "machine_validation_" + snapshot["machine_validation"]
    return _response(status, code, output_files=[*OUTPUTS, "stage-manifest.json"],
                     ready_for_draft=draft["ready_for_draft"], message="Review the blocked source scope before consuming a draft.")


def _recompute_committed(manifest_path: Path, stage_path: Path, job: dict[str, Any],
                         *, expected_request_hash: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    validated = validate_stage(stage_path, expected_stage_type="source_advance")
    record = validated["manifest"]
    if record.get("job_id") != job.get("job_id") or record.get("input_identity") != job.get("input_identity") or record.get("source_sha256") != job.get("source_sha256"):
        raise ContractError("advance_identity_mismatch", "Advance snapshot does not match the currently registered source identity.")
    roles = {item.get("role"): item.get("path") for item in record.get("inputs", []) if isinstance(item, dict)}
    candidate_path = roles.get("candidate_stage_manifest")
    review_path = roles.get("review_stage_manifest")
    if not isinstance(candidate_path, str) or not isinstance(review_path, str):
        raise ContractError("advance_inputs_missing", "Advance stage does not bind candidate and review stage manifests.")
    candidate_path = str(resolve_local_path(candidate_path, require_exists=True))
    review_path = str(resolve_local_path(review_path, require_exists=True))
    committed_draft = load_json(validated["output_paths"]["draft-input.json"])
    allow_controlled_test = committed_draft.get("allow_controlled_test")
    if not isinstance(allow_controlled_test, bool):
        raise ContractError("advance_request_binding_invalid", "Committed controlled-test policy is missing or invalid.")
    replay_request = {"schema_version": "1.0", "manifest_path": str(manifest_path), "stage_id": record["stage_id"],
        "candidate_stage_manifest_path": candidate_path, "review_stage_manifest_path": review_path,
        "allow_controlled_test": allow_controlled_test}
    replay_hash = request_sha256(replay_request)
    if replay_hash != record.get("request_sha256") or (expected_request_hash is not None and replay_hash != expected_request_hash):
        raise ContractError("advance_request_hash_mismatch", "Committed controlled-test policy does not match the advance request identity.")
    candidates, inventory, review, risk_map, _, candidate_contexts = _review_context(manifest_path, Path(candidate_path), Path(review_path), job)
    dependencies = _dependency_hashes(Path(candidate_path), Path(review_path))
    snapshot, draft = _decision(job, candidates, inventory, review, risk_map, dependencies, candidate_contexts,
                                allow_controlled_test=allow_controlled_test)
    expected = {"machine-snapshot.json": canonical_json(snapshot), "draft-input.json": canonical_json(draft)}
    for name, contents in expected.items():
        output_path = validated["output_paths"].get(name)
        if output_path is None or output_path.read_bytes() != contents:
            raise ContractError("snapshot_recomputation_mismatch", "Committed release scope differs from the scope recomputed from current source and review evidence.")
    return snapshot, draft


def _validate(request_path: Path) -> int:
    request = _request(request_path, VALIDATE_FIELDS)
    manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
    registration = validate_job_manifest(manifest_path)
    job = registration["manifest"]
    stage_path = resolve_local_path(request["stage_manifest_path"], require_exists=True)
    validated = validate_stage(stage_path, expected_stage_type="source_advance")
    candidate_path = next((item.get("path") for item in validated["manifest"].get("inputs", [])
                            if isinstance(item, dict) and item.get("role") == "candidate_stage_manifest"), None)
    if not isinstance(candidate_path, str):
        raise ContractError("advance_inputs_missing", "Advance stage does not bind its source candidate.")
    from quality_control import assert_accepted_source_candidate
    assert_accepted_source_candidate(manifest_path, resolve_local_path(candidate_path, require_exists=True))
    snapshot, draft = _recompute_committed(manifest_path, stage_path, job)
    status = "complete" if snapshot["machine_validation"] in {"pass", "partial"} else "blocked"
    return _response(status, "validated" if status == "complete" else "machine_validation_" + snapshot["machine_validation"],
                     ready_for_draft=draft["ready_for_draft"])


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    advance_parser = subparsers.add_parser("advance", help="Create a machine snapshot and draft-input scope.")
    advance_parser.add_argument("--request", required=True, type=Path)
    validate_parser = subparsers.add_parser("validate", help="Recompute and validate a committed draft scope.")
    validate_parser.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        safe_request = resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd() / args.request), require_exists=True)
        return _advance(safe_request) if args.command == "advance" else _validate(safe_request)
    except ContractError as error:
        if error.code in {"input_changed", "stage_conflict", "source_hash_mismatch", "policy_hash_mismatch", "snapshot_recomputation_mismatch"}:
            return _response("conflict", error.code, message=str(error))
        if error.code in {"candidate_pages_incomplete", "candidate_source_mismatch", "candidate_identity_mismatch", "review_identity_mismatch", "review_request_hash_mismatch", "controlled_test_forbidden", "risk_map_invalid", "accepted_revision_mismatch"}:
            return _response("blocked", error.code, message=str(error))
        return _response("rejected", error.code, message=str(error))
    except (OSError, ValueError, KeyError, TypeError):
        return _response("rejected", "filesystem_or_manifest_error")


if __name__ == "__main__":
    raise SystemExit(main())
