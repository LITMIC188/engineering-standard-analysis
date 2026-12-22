"""Record version- and scope-bound package review submissions."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from audit_bundle import load_bundle_stage
from job_contract import ContractError, canonical_json, hash_file, is_link_or_reparse, is_within, load_json, resolve_local_path
from json_io import configure_utf8_output
from review_vault import load_review_vault_verify_stage
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_workflow_stage,
    validate_workflow_document, validate_workflow_job)


EXIT = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}


def _say(status: str, code: str, files: list[str] | None = None,
         next_steps: list[str] | None = None) -> int:
    print(json.dumps({"status": status, "code": code, "output_files": files or [], "next_steps": next_steps or []},
                     ensure_ascii=False, sort_keys=True))
    return EXIT[status]


def _validate_document(value: dict[str, Any], schema: str) -> None:
    validate_workflow_document(value, schema)


def _proof_material(verified: dict[str, Any], path: Path) -> dict[str, Any]:
    matches = [item for item in verified["user_materials"] if Path(item["path"]).resolve() == path]
    if len(matches) != 1:
        raise WorkflowError("review_material_proof_missing", "The exact submitted file is not covered by the current Review Vault verify proof.")
    return matches[0]


def _check_bundle_scope(decision: dict[str, Any], bundle: dict[str, Any]) -> dict[str, Any]:
    report = bundle["bundle"]
    if any(decision[key] != report[key] for key in
           ("job_id", "input_identity", "standard_id", "edition", "source_sha256")):
        raise WorkflowError("decision_source_identity_mismatch", "The decision is bound to a different job or source identity.")
    if decision["quality_epoch"] != bundle["quality_epoch"]:
        raise WorkflowError("decision_quality_epoch_mismatch", "The decision was made against a different quality epoch.")
    packages = [item for item in bundle["packages"] if item["stable_id"] == decision["package_id"]]
    if len(packages) != 1:
        raise WorkflowError("package_scope_missing", "The decision package ID does not name exactly one current package.")
    package = packages[0]
    if (decision["package_version"] != package["package_version"] or decision["topic"] != package["topic"]):
        raise WorkflowError("package_version_mismatch", "The decision package version or topic differs from the current bundle.")
    expected_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                      for item in package["items"]]
    if decision["scope_items"] != expected_items:
        raise WorkflowError("package_scope_mismatch", "The decision must cover every current package item exactly once with its current hash.")
    scope_value = {"package_id": package["stable_id"], "package_version": package["package_version"],
                   "items": expected_items}
    scope_hash = hashlib.sha256(canonical_json(scope_value)).hexdigest()
    if decision["scope_sha256"] != scope_hash:
        raise WorkflowError("package_scope_hash_mismatch", "The decision scope hash does not match its complete current item scope.")
    expected_exceptions = [{"exception_id": item["exception_id"], "content_sha256": item["content_sha256"]}
                           for item in package["exceptions"]]
    submitted_exceptions = [{"exception_id": item["exception_id"], "content_sha256": item["content_sha256"]}
                            for item in decision["exception_dispositions"]]
    if submitted_exceptions != expected_exceptions:
        raise WorkflowError("exception_scope_mismatch", "The decision must cover every current package exception exactly once with its current hash.")
    return package


def _check_reviewer(decision: dict[str, Any], config: dict[str, Any], package: dict[str, Any], bundle: dict[str, Any]) -> None:
    if config["reviewer_id"] != decision["reviewer_id"]:
        raise WorkflowError("reviewer_identity_mismatch", "Decision reviewer_id differs from the submitted reviewer configuration.")
    identity = bundle["bundle"]
    scope = config["authorized_scope"]
    expected = {"standard_id": identity["standard_id"], "edition": identity["edition"],
                "topic": package["topic"], "package_id": package["stable_id"]}
    if scope != expected:
        raise WorkflowError("reviewer_scope_unauthorized", "Reviewer configuration does not authorize this exact standard, edition, topic, and package.")
    if not set(decision["reviewer_roles"]).issubset(config["authorized_roles"]):
        raise WorkflowError("reviewer_role_unauthorized", "The reviewer configuration does not authorize every submitted role.")
    if decision["decision"] != "accept" and "package_review" not in decision["reviewer_roles"]:
        raise WorkflowError("package_review_role_required", "A package-level hold requires the explicitly authorized package_review role.")


def _source_risk_tiers(package: dict[str, Any], bundle: dict[str, Any]) -> dict[str, str]:
    source_block_ids = {source["block_id"] for item in package["items"]
        for source in item["content"]["source_blocks"] if isinstance(source.get("block_id"), str)}
    stage_inputs = {item["role"]: item["path"] for item in bundle["stage"]["manifest"]["inputs"]}
    sampling_path = stage_inputs.get("sampling_stage_manifest")
    if not isinstance(sampling_path, str):
        return {block_id: "unknown" for block_id in source_block_ids}
    from sampling import load_sampling_stage
    sampling = load_sampling_stage(Path(sampling_path), allow_controlled_test=bundle["test_only"])
    review_path = next((item["path"] for item in sampling["stage"]["manifest"]["inputs"]
        if item["role"] == "source_review_stage_manifest"), None)
    if not isinstance(review_path, str):
        return {block_id: "unknown" for block_id in source_block_ids}
    from source_review import load_review_stage
    review = load_review_stage(Path(review_path))
    risk_path = next((item["path"] for item in review["manifest"]["inputs"] if item["role"] == "risk_map"), None)
    if not isinstance(risk_path, str):
        return {block_id: "unknown" for block_id in source_block_ids}
    risk_map = load_json(Path(risk_path))
    if risk_map.get("source_sha256") != bundle["bundle"]["source_sha256"] or not isinstance(risk_map.get("blocks"), list):
        return {block_id: "unknown" for block_id in source_block_ids}
    tiers: dict[str, str] = {}
    for row in risk_map["blocks"]:
        if isinstance(row, dict) and row.get("block_id") in source_block_ids:
            value = row.get("risk_tier")
            if value not in {"ordinary", "engineering", "safety_critical"}:
                tiers[row["block_id"]] = "unknown"
            elif row["block_id"] not in tiers or value == "safety_critical":
                tiers[row["block_id"]] = value
    conflicted = {block_id for card in review["cards"].get("cards", [])
        if card.get("category") == "risk_map_conflict" for block_id in card.get("affected_block_ids", [])}
    for block_id in source_block_ids:
        if block_id not in tiers or block_id in conflicted:
            tiers[block_id] = "unknown"
    return tiers


def _required_acceptance_roles(package: dict[str, Any], source_risk_tiers: dict[str, str]) -> set[str]:
    roles = {"package_review"}
    for item in package["items"]:
        content = item["content"]
        if any(block["source_mode"] == "pending_review" for block in content["source_blocks"]):
            roles.add("source_review")
        for requirement in content["requirements"]:
            risk = str(requirement["risk_tier"]).casefold()
            if risk == "engineering":
                roles.add("engineering_review")
            elif risk in {"safety_critical", "safety-critical"}:
                roles.update({"engineering_review", "safety_review"})
            elif risk == "unknown":
                roles.update({"engineering_review", "safety_review"})
            if requirement["applicability"] == "unknown":
                roles.add("engineering_review")
    for risk in source_risk_tiers.values():
        if risk in {"safety_critical", "unknown"}:
            roles.update({"engineering_review", "safety_review"})
        elif risk == "engineering":
            roles.add("engineering_review")
    return roles


def _check_source_pending_closure(decision: dict[str, Any], package: dict[str, Any], bundle: dict[str, Any], verified: dict[str, Any]) -> set[str]:
    pending = [item for item in package.get("exceptions", []) if item.get("type") == "source_pending_review"]
    if not pending:
        return set()
    if any(item.get("disposition") != "accept" for item in decision["exception_dispositions"]):
        raise WorkflowError("acceptance_pending", "Source-pending exceptions require an explicit accepted disposition.")
    transaction = verified["transaction"]["transaction"]
    vault_root = resolve_local_path(transaction["review_vault_root"], require_exists=True)
    by_path = {str(Path(item["path"]).as_posix()): item for item in decision["approval_evidence"]}
    expected_scope = [{"exception_id": item["exception_id"], "exception_sha256": item["content_sha256"],
        "affected_item_ids": item["affected_item_ids"], "affected_requirement_ids": item["affected_requirement_ids"],
        "source_locators": item["details"]["source_locators"]} for item in pending]
    closed_requirements = {req for item in pending for req in item["affected_requirement_ids"]}
    expected_fields = {"schema_version", "review_category", "reviewer_id", "job_id", "source_sha256",
        "package_id", "package_version", "quality_epoch", "evidence_kind", "conclusion", "reviewed_at", "source_scope"}
    for relative, evidence_ref in by_path.items():
        if not relative.casefold().endswith(".json"):
            continue
        path = resolve_local_path(str(vault_root / Path(relative)), require_exists=True)
        try:
            evidence = load_json(path)
            reviewed_at = datetime.fromisoformat(evidence["reviewed_at"])
        except (WorkflowError, OSError, ValueError, KeyError, TypeError):
            continue
        if reviewed_at.tzinfo is None or reviewed_at.utcoffset() is None:
            continue
        identity = bundle["bundle"]
        if (set(evidence) == expected_fields and evidence.get("schema_version") == "1.0" and evidence.get("review_category") == "source_review"
                and evidence.get("conclusion") == "accepted" and evidence.get("reviewer_id") == decision["reviewer_id"]
                and evidence.get("job_id") == identity["job_id"]
                and evidence.get("source_sha256") == identity["source_sha256"]
                and evidence.get("package_id") == package["stable_id"]
                and evidence.get("package_version") == package["package_version"]
                and evidence.get("quality_epoch") == package["quality_epoch"]
                and evidence.get("evidence_kind") == decision["evidence_kind"] in {"actual", "test_only"}
                and evidence.get("source_scope") == expected_scope):
            return closed_requirements
    raise WorkflowError("acceptance_pending", "Every pending source exception requires exact, current professional source-review evidence.")


def _check_acceptance(decision: dict[str, Any], config: dict[str, Any], package: dict[str, Any], bundle: dict[str, Any], verified: dict[str, Any]) -> None:
    if not decision["approval_evidence"]:
        raise WorkflowError("acceptance_pending", "An accept decision requires current, Vault-verified package approval evidence.")
    if not config["config_evidence"]:
        raise WorkflowError("acceptance_pending", "An accept decision requires Vault-verified reviewer authorization evidence.")
    source_exceptions = [item for item in package.get("exceptions", []) if item.get("type") == "source_pending_review"]
    if len(source_exceptions) != len(package.get("exceptions", [])):
        raise WorkflowError("acceptance_pending", "Every package exception needs a supported current professional resolution before acceptance.")
    closed_requirements = _check_source_pending_closure(decision, package, bundle, verified)
    unresolved = set(package.get("unresolved_requirements", []))
    if unresolved - closed_requirements:
        raise WorkflowError("acceptance_pending", "Unresolved or unknown requirements prevent package acceptance.")
    if any(str(requirement.get("risk_tier", "unknown")).casefold() == "unknown"
           for item in package["items"] for requirement in item["content"]["requirements"]):
        raise WorkflowError("acceptance_pending", "Unknown requirement risk prevents package acceptance.")
    if any(str(requirement.get("requirement_level", "unknown")).casefold() == "unknown"
           for item in package["items"] for requirement in item["content"]["requirements"]):
        raise WorkflowError("acceptance_pending", "Unknown requirement level prevents package acceptance.")
    if package.get("semantic_status") == "not_executed" or package.get("reference_status") == "not_executed":
        raise WorkflowError("acceptance_pending", "Semantic and reference checks must be executed before package acceptance.")
    source_risk_tiers = _source_risk_tiers(package, {"stage": bundle["stage"], "bundle": bundle["bundle"],
        "test_only": bundle["test_only"]})
    if any(risk == "unknown" for risk in source_risk_tiers.values()):
        raise WorkflowError("acceptance_pending", "Source risk is missing, conflicted, or unknown for a package source block.")
    required_roles = _required_acceptance_roles(package, source_risk_tiers)
    decision_roles = set(decision["reviewer_roles"])
    authorized_roles = set(config["authorized_roles"])
    required_extra_roles = set(config["required_extra_roles"])
    extra_required = required_roles - {"package_review"}
    if (not required_roles.issubset(decision_roles) or not required_roles.issubset(authorized_roles)
            or not extra_required.issubset(required_extra_roles)
            or not required_extra_roles.issubset(decision_roles)
            or not required_extra_roles.issubset(authorized_roles)):
        raise WorkflowError("acceptance_pending", "The current package requires reviewer roles that are not fully authorized and submitted.")


def _load_and_check(request_path: Path, *, allow_controlled_test: bool | None = None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], Path, Path, Path, dict[str, Any], dict[str, Any]]:
    request = load_workflow_request(request_path, "package_review_request")
    consumer_allows_controlled = request["allow_controlled_test"] if allow_controlled_test is None else allow_controlled_test
    if request["allow_controlled_test"] and not consumer_allows_controlled:
        raise WorkflowError("controlled_test_forbidden", "The current caller has not authorized this test-only package review.")
    job_manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
    job = validate_workflow_job(job_manifest_path)
    bundle_path = resolve_local_path(request["bundle_stage_manifest_path"], require_exists=True)
    bundle = load_bundle_stage(bundle_path, allow_controlled_test=consumer_allows_controlled)
    if job_manifest_path != bundle["stage"]["job"]["manifest_path"]:
        raise WorkflowError("bundle_job_mismatch", "The requested job does not match the current audit bundle.")
    verify_path = resolve_local_path(request["review_vault_verify_stage_manifest_path"], require_exists=True)
    verified = load_review_vault_verify_stage(verify_path, allow_controlled_test=consumer_allows_controlled)
    if verified["report"]["bundle_stage_manifest_path"] != str(bundle_path):
        raise WorkflowError("verify_bundle_mismatch", "The Review Vault proof is bound to a different audit bundle.")
    decision_path = resolve_local_path(request["decision_path"], require_exists=True)
    config_path = resolve_local_path(request["reviewer_config_path"], require_exists=True)
    decision_proof = _proof_material(verified, decision_path)
    config_proof = _proof_material(verified, config_path)
    decision = load_json(decision_path)
    config = load_json(config_path)
    _validate_document(decision, "package_review_decision")
    _validate_document(config, "package_review_reviewer_config")
    if (hash_file(decision_path) != decision_proof["file_sha256"]
            or hash_file(config_path) != config_proof["file_sha256"]):
        raise WorkflowError("review_material_changed", "A submitted decision or reviewer configuration changed after Vault verification.")
    package = _check_bundle_scope(decision, bundle)
    _check_reviewer(decision, config, package, bundle)
    if decision["decision"] == "hold" and any(item["disposition"] != "hold" for item in decision["exception_dispositions"]):
        raise WorkflowError("hold_exception_disposition_invalid", "A hold submission cannot resolve or accept package exceptions.")
    evidence_proofs = []
    for evidence in decision["approval_evidence"]:
        evidence_path = resolve_local_path(str(Path(verified["transaction"]["transaction"]["review_vault_root"]) / evidence["path"]), require_exists=True)
        proof = _proof_material(verified, evidence_path)
        if hash_file(evidence_path) != evidence["sha256"] or proof["file_sha256"] != evidence["sha256"]:
            raise WorkflowError("approval_evidence_mismatch", "An approval evidence reference is not covered by matching current Vault bytes.")
        evidence_proofs.append(proof)
    config_evidence_proofs = []
    vault_root = resolve_local_path(verified["transaction"]["transaction"]["review_vault_root"], require_exists=True)
    for evidence in config["config_evidence"]:
        relative = Path(evidence["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise WorkflowError("reviewer_config_evidence_path_invalid", "Reviewer configuration evidence must use a safe Vault-relative path.")
        evidence_path = resolve_local_path(str(vault_root / relative), require_exists=True)
        if not is_within(evidence_path, vault_root):
            raise WorkflowError("reviewer_config_evidence_path_invalid", "Reviewer configuration evidence must remain within the verified Vault.")
        proof = _proof_material(verified, evidence_path)
        if hash_file(evidence_path) != evidence["sha256"] or proof["file_sha256"] != evidence["sha256"]:
            raise WorkflowError("reviewer_config_evidence_mismatch", "Reviewer authorization evidence is not covered by matching current Vault bytes.")
        config_evidence_proofs.append(proof)
    all_materials = [decision_proof, config_proof, *evidence_proofs, *config_evidence_proofs]
    if decision["evidence_kind"] != config["evidence_kind"]:
        raise WorkflowError("review_evidence_kind_mismatch", "Decision and reviewer configuration evidence kinds differ.")
    test_only = bool(bundle["test_only"] or verified["test_only"] or decision["evidence_kind"] == "test_only")
    if test_only and decision["evidence_kind"] != "test_only":
        raise WorkflowError("review_evidence_kind_mismatch", "Synthetic or controlled inputs cannot be represented as actual reviewer evidence.")
    if test_only and not request["allow_controlled_test"]:
        raise WorkflowError("controlled_test_forbidden", "Test-only review evidence requires explicit consumer authorization.")
    if test_only and any(item["evidence_kind"] != "test_only" for item in all_materials):
        raise WorkflowError("review_evidence_kind_mismatch", "Test-only submission materials must all retain their test-only classification.")
    if decision["decision"] == "accept":
        _check_acceptance(decision, config, package, bundle, verified)
    if decision["decision"] not in {"hold", "accept", "revise"}:
        raise WorkflowError("decision_not_implemented", "The requested package-review decision is not supported.")
    return request, job, bundle, bundle_path, verify_path, decision_path, decision, config | {"_config_path": config_path, "_verified": verified, "_decision_proof": decision_proof, "_config_proof": config_proof, "_evidence_proofs": evidence_proofs, "_config_evidence_proofs": config_evidence_proofs, "_test_only": test_only}


def _build_submission(decision: dict[str, Any], config: dict[str, Any], bundle: dict[str, Any]) -> dict[str, Any]:
    verified = config["_verified"]
    transaction = verified["transaction"]["transaction"]
    report = bundle["bundle"]
    vault_proof = {"review_vault_root": transaction["review_vault_root"],
        "transaction_id": transaction["transaction_id"],
        "bundle_identity_sha256": config["_decision_proof"]["bundle_identity_sha256"],
        "decision_relative_path": config["_decision_proof"]["relative_path"],
        "reviewer_config_relative_path": config["_config_proof"]["relative_path"],
        "cli_identity": config["_decision_proof"]["cli_identity"]}
    outcome = {"hold": "held", "accept": "accepted", "revise": "revise_requested"}[decision["decision"]]
    return {"schema_version": "1.0", "command": "submit", "status": outcome, "code": outcome,
        "submission_id": decision["submission_id"], "reviewer_id": decision["reviewer_id"],
        "submitted_at": decision["submitted_at"], "job_id": report["job_id"],
        "input_identity": report["input_identity"], "standard_id": report["standard_id"],
        "edition": report["edition"], "source_sha256": report["source_sha256"],
        "package_id": decision["package_id"], "package_version": decision["package_version"],
        "topic": decision["topic"], "scope_items": decision["scope_items"],
        "scope_sha256": decision["scope_sha256"], "quality_epoch": decision["quality_epoch"],
        "exception_dispositions": decision["exception_dispositions"], "decision": decision["decision"],
        "reviewer_roles": decision["reviewer_roles"], "evidence_kind": decision["evidence_kind"],
        "test_only": config["_test_only"], "decision_sha256": hash_file(Path(config["_decision_proof"]["path"])),
        "reviewer_config_sha256": hash_file(Path(config["_config_proof"]["path"])),
        "approval_evidence": decision["approval_evidence"], "vault_proof": vault_proof}


def _read_history_snapshot(stage_dir: Path, job: dict[str, Any]) -> dict[str, Any]:
    stage_path = stage_dir / "stage-manifest.json"
    stage = validate_workflow_stage(stage_path, expected_stage_type="package_review_submit",
                                    required_outputs={"submission.json", "ledger.json"},
                                    allow_controlled_test=True)
    record = stage["manifest"]
    _validate_document(record, "workflow_stage_manifest")
    manifest = job["manifest"]
    if (record.get("stage_type") != "package_review_submit" or record.get("stage_id") != stage_dir.name
            or any(record.get(key) != manifest.get(key)
                   for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256"))):
        raise WorkflowError("package_review_history_identity_mismatch", "A package-review ledger snapshot is not bound to this registered job.")
    if record.get("manifest_sha256") != hashlib.sha256(canonical_json(
            {key: value for key, value in record.items() if key != "manifest_sha256"})).hexdigest():
        raise WorkflowError("package_review_history_manifest_mismatch", "A package-review stage manifest failed its integrity check.")
    outputs = stage["output_paths"]
    if set(outputs) != {"submission.json", "ledger.json"}:
        raise WorkflowError("package_review_history_outputs_invalid", "A package-review snapshot must commit exactly its submission and ledger.")
    submission = load_json(outputs["submission.json"])
    ledger = load_json(outputs["ledger.json"])
    _validate_document(submission, "package_review_submission")
    _validate_document(ledger, "package_review_ledger")
    if (ledger["job_id"] != submission["job_id"] or not ledger["events"]
            or ledger["events"][-1] != submission):
        raise WorkflowError("package_review_history_ledger_invalid", "A package-review snapshot ledger does not end with its committed submission.")
    for event in ledger["events"]:
        _validate_document(event, "package_review_submission")
        if event["job_id"] != ledger["job_id"]:
            raise WorkflowError("package_review_history_job_mismatch", "A ledger event belongs to a different registered job.")
    ids = [event["submission_id"] for event in ledger["events"]]
    if len(ids) != len(set(ids)):
        raise WorkflowError("package_review_history_duplicate_id", "A package-review ledger snapshot contains duplicate submission IDs.")
    _validate_history_origin(stage, submission, job)
    return ledger


def _validate_history_origin(stage: dict[str, Any], submission: dict[str, Any], job: dict[str, Any]) -> None:
    record = stage["manifest"]
    inputs = {item["role"]: item for item in record["inputs"]}
    required = {"request", "job_manifest", "bundle_stage_manifest", "review_vault_verify_stage_manifest",
                "decision", "reviewer_config"}
    if not required.issubset(inputs):
        raise WorkflowError("package_review_history_origin_mismatch", "A package-review event is missing its original decision or verification inputs.")
    request_path = resolve_local_path(inputs["request"]["path"], require_exists=True)
    request = load_workflow_request(request_path, "package_review_request")
    if (hashlib.sha256(canonical_json(request)).hexdigest() != record["request_sha256"]
            or request["stage_id"] != record["stage_id"]
            or resolve_local_path(request["manifest_path"], require_exists=True) != Path(inputs["job_manifest"]["path"])):
        raise WorkflowError("package_review_history_origin_mismatch", "A package-review event request no longer matches its committed stage binding.")
    expected_input_paths = {
        "bundle_stage_manifest": request["bundle_stage_manifest_path"],
        "review_vault_verify_stage_manifest": request["review_vault_verify_stage_manifest_path"],
        "decision": request["decision_path"], "reviewer_config": request["reviewer_config_path"],
    }
    if any(Path(inputs[role]["path"]) != resolve_local_path(path, require_exists=True)
           for role, path in expected_input_paths.items()):
        raise WorkflowError("package_review_history_origin_mismatch", "A package-review event's recorded inputs differ from its original request.")
    decision_path = resolve_local_path(inputs["decision"]["path"], require_exists=True)
    config_path = resolve_local_path(inputs["reviewer_config"]["path"], require_exists=True)
    decision, config = load_json(decision_path), load_json(config_path)
    _validate_document(decision, "package_review_decision")
    _validate_document(config, "package_review_reviewer_config")

    bundle_path = Path(inputs["bundle_stage_manifest"]["path"])
    if load_json(bundle_path).get("stage_type") == "received_audit_bundle":
        from received_bundle import load_received_history_manifest

        bundle = load_received_history_manifest(bundle_path, allow_controlled_test=request["allow_controlled_test"])
    else:
        bundle_stage = validate_workflow_stage(bundle_path, expected_stage_type="audit_bundle",
            required_outputs={"bundle-manifest.json"}, allow_controlled_test=True)
        bundle = load_json(bundle_stage["output_paths"]["bundle-manifest.json"])
        _validate_document(bundle, "audit_bundle_manifest")
    verify_stage = validate_workflow_stage(Path(inputs["review_vault_verify_stage_manifest"]["path"]),
        expected_stage_type="review_vault_verify", required_outputs={"verify-report.json"}, allow_controlled_test=True)
    verify_request_input = next((item for item in verify_stage["manifest"]["inputs"] if item["role"] == "request"), None)
    if verify_request_input is None:
        raise WorkflowError("package_review_history_origin_mismatch", "The original Vault verify stage has no request binding.")
    verify_request_path = resolve_local_path(verify_request_input["path"], require_exists=True)
    verify_request = load_workflow_request(verify_request_path, "review_vault_request")
    if (hashlib.sha256(canonical_json(verify_request)).hexdigest() != verify_stage["manifest"]["request_sha256"]
            or resolve_local_path(verify_request["bundle_stage_manifest_path"], require_exists=True)
                != Path(inputs["bundle_stage_manifest"]["path"])):
        raise WorkflowError("package_review_history_origin_mismatch", "The original Vault proof is not bound to the event's bundle stage.")
    verify_report = load_json(verify_stage["output_paths"]["verify-report.json"])
    _validate_document(verify_report, "review_vault_report")
    proof_view = {"user_materials": verify_report["user_materials"]}
    decision_proof = _proof_material(proof_view, decision_path)
    config_proof = _proof_material(proof_view, config_path)
    vault_root = resolve_local_path(verify_report["review_vault_root"], require_exists=True)
    config_evidence_proofs = []
    for evidence in config["config_evidence"]:
        relative = Path(evidence["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise WorkflowError("package_review_history_origin_mismatch", "Historical reviewer evidence has an unsafe path.")
        evidence_path = resolve_local_path(str(vault_root / relative), require_exists=True)
        proof = _proof_material(proof_view, evidence_path)
        if not is_within(evidence_path, vault_root) or hash_file(evidence_path) != evidence["sha256"] or proof["file_sha256"] != evidence["sha256"]:
            raise WorkflowError("package_review_history_origin_mismatch", "Historical reviewer authorization evidence no longer matches its Vault proof.")
        config_evidence_proofs.append(proof)
    approval_proofs = []
    for evidence in decision["approval_evidence"]:
        relative = Path(evidence["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise WorkflowError("package_review_history_origin_mismatch", "Historical approval evidence has an unsafe path.")
        evidence_path = resolve_local_path(str(vault_root / relative), require_exists=True)
        proof = _proof_material(proof_view, evidence_path)
        if not is_within(evidence_path, vault_root) or hash_file(evidence_path) != evidence["sha256"] or proof["file_sha256"] != evidence["sha256"]:
            raise WorkflowError("package_review_history_origin_mismatch", "Historical package approval evidence no longer matches its Vault proof.")
        approval_proofs.append(proof)
    expected_evidence_inputs = {
        **{f"approval_evidence_{index:04d}": proof for index, proof in enumerate(approval_proofs)},
        **{f"reviewer_config_evidence_{index:04d}": proof for index, proof in enumerate(config_evidence_proofs)},
    }
    actual_evidence_inputs = {role: item for role, item in inputs.items()
                              if role.startswith("approval_evidence_") or role.startswith("reviewer_config_evidence_")}
    if set(actual_evidence_inputs) != set(expected_evidence_inputs) or any(
            Path(actual_evidence_inputs[role]["path"]) != Path(proof["path"])
            or actual_evidence_inputs[role]["sha256"] != proof["file_sha256"]
            for role, proof in expected_evidence_inputs.items()):
        raise WorkflowError("package_review_history_origin_mismatch", "Historical evidence inputs differ from their original Vault-verified material references.")

    verified = {"transaction": {"transaction": {
        "review_vault_root": verify_report["review_vault_root"],
        "transaction_id": verify_report.get("transaction_id", "")}},
        "user_materials": verify_report["user_materials"]}
    test_only = bool(bundle.get("test_only") or verify_report["test_only"] or decision["evidence_kind"] == "test_only")
    config_with_proofs = config | {"_verified": verified, "_decision_proof": decision_proof,
        "_config_proof": config_proof, "_test_only": test_only}
    expected = _build_submission(decision, config_with_proofs, {"bundle": bundle})
    if expected != submission:
        raise WorkflowError("package_review_history_origin_mismatch", "A committed package-review event differs from its original verified decision, reviewer configuration, or source identity.")


def _collect_prior_ledger(job: dict[str, Any]) -> tuple[list[dict[str, Any]], list[tuple[Path, dict[str, Any]]]]:
    stages_root = Path(job["job_dir"]) / "workflow-stages"
    if not stages_root.is_dir():
        return [], []
    snapshots: list[tuple[Path, dict[str, Any]]] = []
    for stage_dir in sorted(stages_root.iterdir()):
        stage_path = stage_dir / "stage-manifest.json"
        if not stage_dir.is_dir() or not stage_path.is_file():
            continue
        raw_stage = load_json(stage_path)
        if raw_stage.get("stage_type") != "package_review_submit":
            continue
        ledger = _read_history_snapshot(stage_dir, job)
        snapshots.append((stage_dir, ledger))
    if not snapshots:
        return [], []
    longest = max(snapshots, key=lambda value: len(value[1]["events"]))[1]["events"]
    origin_events: dict[str, dict[str, Any]] = {}
    for _, ledger in snapshots:
        origin = ledger["events"][-1]
        submission_id = origin["submission_id"]
        if submission_id in origin_events:
            raise WorkflowError("package_review_history_origin_mismatch", "A package-review submission has more than one committed origin stage.")
        origin_events[submission_id] = origin
    for _, ledger in snapshots:
        events = ledger["events"]
        if events != longest[:len(events)]:
            raise WorkflowError("package_review_history_fork", "Committed package-review ledger snapshots do not share one immutable event prefix.")
    for event in longest:
        if origin_events.get(event["submission_id"]) != event:
            raise WorkflowError("package_review_history_origin_mismatch", "Every ledger event must match one unique committed origin stage.")
    return longest, snapshots


def _submit_locked(request_path: Path, request: dict[str, Any], job: dict[str, Any],
                   bundle: dict[str, Any], bundle_path: Path, verify_path: Path,
                   decision_path: Path, decision: dict[str, Any], config: dict[str, Any],
                   submission: dict[str, Any], stage_dir: Path) -> int:
    if stage_dir.exists():
        stage_path = stage_dir / "stage-manifest.json"
        existing = validate_workflow_stage(stage_path, expected_stage_type="package_review_submit",
            required_outputs={"submission.json", "ledger.json"}, allow_controlled_test=request["allow_controlled_test"])
        if existing["manifest"].get("request_sha256") != hashlib.sha256(canonical_json(request)).hexdigest():
            raise WorkflowError("stage_request_conflict", "This stage_id is already bound to a different package-review request.")
        loaded = load_package_review_stage(stage_path, allow_controlled_test=request["allow_controlled_test"])
        if loaded["submission"] != submission:
            raise WorkflowError("package_review_replay_conflict", "The current submission differs from this immutable package-review event.")
        names = [*map(str, existing["output_paths"].values()), str(stage_path)]
        return _say("complete", submission["code"], names)
    prior_events, prior_snapshots = _collect_prior_ledger(job)
    duplicate = next((event for event in prior_events if event["submission_id"] == submission["submission_id"]), None)
    if duplicate is not None:
        if duplicate != submission:
            raise WorkflowError("submission_id_payload_conflict", "This submission_id is already bound to different decision, reviewer, evidence, or scope data.")
        original_dir = next((directory for directory, snapshot in prior_snapshots
                             if snapshot["events"][-1]["submission_id"] == submission["submission_id"]), None)
        if original_dir is None:
            raise WorkflowError("package_review_history_missing", "The prior submission event has no committed ledger snapshot.")
        output_paths = [original_dir / "submission.json", original_dir / "ledger.json", original_dir / "stage-manifest.json"]
        return _say("complete", submission["code"], [str(path) for path in output_paths])
    ledger = {"schema_version": "1.0", "job_id": submission["job_id"], "events": [*prior_events, submission]}
    _validate_document(ledger, "package_review_ledger")
    submission_bytes = canonical_json(submission)
    ledger_bytes = canonical_json(ledger)
    inputs = []
    for role, path in (("request", request_path), ("job_manifest", job["manifest_path"]),
                       ("bundle_stage_manifest", bundle_path), ("review_vault_verify_stage_manifest", verify_path),
                       ("decision", decision_path), ("reviewer_config", config["_config_path"])):
        inputs.append({"role": role, "path": str(path), "sha256": hash_file(path)})
    for index, proof in enumerate(config["_evidence_proofs"]):
        inputs.append({"role": f"approval_evidence_{index:04d}", "path": proof["path"], "sha256": proof["file_sha256"]})
    for index, proof in enumerate(config["_config_evidence_proofs"]):
        inputs.append({"role": f"reviewer_config_evidence_{index:04d}", "path": proof["path"], "sha256": proof["file_sha256"]})
    outputs = {"submission.json": submission_bytes, "ledger.json": ledger_bytes}
    record = build_workflow_stage_record(job=job, stage_id=request["stage_id"], stage_type="package_review_submit",
        request=request, inputs=inputs, outputs=[{"path": name, "sha256": hashlib.sha256(raw).hexdigest()}
                                                 for name, raw in outputs.items()])
    commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=outputs)
    return _say("complete", submission["code"], [str(stage_dir / name) for name in outputs] + [str(stage_dir / "stage-manifest.json")])


def submit(request_path: Path) -> int:
    request, job, bundle, bundle_path, verify_path, decision_path, decision, config = _load_and_check(request_path)
    submission = _build_submission(decision, config, bundle)
    _validate_document(submission, "package_review_submission")
    stage_dir = resolve_workflow_stage_directory(job, request["stage_id"])
    stages_root = stage_dir.parent
    stages_root.mkdir(parents=True, exist_ok=True)
    lock_path = stages_root / ".package-review.write.lock"
    if is_link_or_reparse(lock_path):
        raise WorkflowError("package_review_lock_unsafe", "The package-review writer lock cannot be a link or reparse point.")
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as error:
        raise WorkflowError("package_review_lock_held", "A package-review writer lock exists; manual inspection is required.") from error
    os.close(lock_fd)
    stage_was_present = stage_dir.exists()
    try:
        result = _submit_locked(request_path, request, job, bundle, bundle_path, verify_path,
                                decision_path, decision, config, submission, stage_dir)
    except BaseException:
        # Keep the lock when a new stage may have been only partly committed.
        if stage_was_present or not stage_dir.exists():
            lock_path.unlink(missing_ok=True)
        raise
    lock_path.unlink()
    return result


def load_package_review_stage(stage_manifest_path: str | Path, *, allow_controlled_test: bool = False) -> dict[str, Any]:
    """Load a typed package-review snapshot and revalidate its live bundle and Vault proof."""
    stage_path = resolve_local_path(str(stage_manifest_path), require_exists=True)
    stage = validate_workflow_stage(stage_path, expected_stage_type="package_review_submit",
                                    allow_controlled_test=allow_controlled_test)
    outputs = stage["output_paths"]
    submission = load_json(outputs["submission.json"])
    ledger = load_json(outputs["ledger.json"])
    _validate_document(submission, "package_review_submission")
    _validate_document(ledger, "package_review_ledger")
    if ledger["job_id"] != submission["job_id"] or not ledger["events"] or ledger["events"][-1] != submission:
        raise WorkflowError("package_review_ledger_mismatch", "The immutable ledger snapshot does not end with this exact submission.")
    request_input = next(item for item in stage["manifest"]["inputs"] if item["role"] == "request")
    request_path = resolve_local_path(request_input["path"], require_exists=True)
    if hash_file(request_path) != request_input["sha256"]:
        raise WorkflowError("package_review_request_changed", "The original package-review request changed after submission.")
    request, job, bundle, _, _, _, decision, config = _load_and_check(request_path,
        allow_controlled_test=allow_controlled_test)
    _, history_snapshots = _collect_prior_ledger(job)
    current_snapshot = next((snapshot for directory, snapshot in history_snapshots
                             if directory.resolve() == stage_path.parent.resolve()), None)
    if current_snapshot != ledger:
        raise WorkflowError("package_review_history_origin_mismatch",
                            "The requested package-review snapshot is absent from the verified immutable ledger history.")
    expected = _build_submission(decision, config, bundle)
    if expected != submission:
        raise WorkflowError("package_review_submission_stale", "Current bundle, proof, or submitted materials differ from this historical package-review event.")
    return {"stage": stage, "submission": submission, "ledger": ledger, "current": True,
            "accepted": submission["status"] == "accepted", "test_only": submission["test_only"]}


def status(request_path: Path) -> int:
    request = load_workflow_request(request_path, "package_review_request")
    job_manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
    job = validate_workflow_job(job_manifest_path)
    stage_dir = resolve_workflow_stage_directory(job, request["stage_id"])
    stage_path = stage_dir / "stage-manifest.json"
    stage = validate_workflow_stage(stage_path, expected_stage_type="package_review_submit",
                                    required_outputs={"submission.json", "ledger.json"},
                                    allow_controlled_test=request["allow_controlled_test"])
    if stage["manifest"].get("request_sha256") != hashlib.sha256(canonical_json(request)).hexdigest():
        raise WorkflowError("stage_request_conflict", "The status request does not identify this immutable package-review submission.")
    loaded = load_package_review_stage(stage_path, allow_controlled_test=request["allow_controlled_test"])
    if not loaded["current"]:
        raise WorkflowError("package_review_submission_stale", "The package-review submission is not current against its verified source materials.")
    paths = [str(path) for path in stage["output_paths"].values()] + [str(stage_path)]
    return _say("complete", loaded["submission"]["code"], paths)


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    submit_cmd = sub.add_parser("submit")
    submit_cmd.add_argument("--request", required=True, type=Path)
    status_cmd = sub.add_parser("status")
    status_cmd.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        request_path = resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd() / args.request), require_exists=True)
        if args.command == "status":
            return status(request_path)
        return submit(request_path)
    except WorkflowError as error:
        if any(part in error.code for part in ("quality_paused", "control_chain", "controlled_test_forbidden", "acceptance_pending")):
            return _say("blocked", error.code, next_steps=[str(error)])
        cli_status = "conflict" if any(part in error.code for part in ("conflict", "mismatch", "stale", "changed", "scope", "duplicate", "lock_held")) else "rejected"
        return _say(cli_status, error.code, next_steps=[str(error)])
    except ContractError as error:
        return _say("rejected", error.code, next_steps=[str(error)])
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return _say("rejected", "filesystem_or_manifest_error")


if __name__ == "__main__":
    raise SystemExit(main())
