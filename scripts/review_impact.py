"""Compare current audit bundles and reference precisely unchanged review evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from audit_bundle import load_bundle_stage
from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path
from json_io import configure_utf8_output
from package_review import load_package_review_stage
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_workflow_job,
    validate_workflow_stage, validate_workflow_document)


EXIT = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}
OUTPUT_NAMES = ("impact-report.json", "inherited-evidence.json", "review-queue.json")


def _say(status: str, code: str, files: list[str] | None = None, next_steps: list[str] | None = None) -> int:
    print(json.dumps({"status": status, "code": code, "output_files": files or [], "next_steps": next_steps or []},
                     ensure_ascii=False, sort_keys=True))
    return EXIT[status]


def _document(value: dict[str, Any], schema_name: str) -> None:
    validate_workflow_document(value, schema_name)


def _request_inputs(request: dict[str, Any]) -> dict[str, Any]:
    manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
    new_job = validate_workflow_job(manifest_path)
    new_path = resolve_local_path(request["new_bundle_stage_manifest_path"], require_exists=True)
    allow_test = request["allow_controlled_test"]
    new = load_bundle_stage(new_path, allow_controlled_test=allow_test)
    if new["stage"]["job"]["manifest_path"] != manifest_path:
        raise WorkflowError("new_bundle_job_mismatch", "manifest_path must identify the job registered to the new bundle.")
    try:
        old_path = resolve_local_path(request["old_bundle_stage_manifest_path"], require_exists=True)
    except ContractError as error:
        if error.code != "path_missing":
            raise
        raise WorkflowError("old_bundle_unverified",
            "The old bundle could not be verified; the entire new package remains pending review.") from error
    try:
        old = load_bundle_stage(old_path, allow_controlled_test=allow_test)
    except ContractError as error:
        if error.code == "controlled_test_forbidden" or any(part in error.code for part in
                ("unsafe", "invalid_path", "invalid_stage_path", "reparse")):
            raise
        raise WorkflowError("old_bundle_unverified",
            "The old bundle could not be verified; the entire new package remains pending review.") from error
    except OSError as error:
        raise WorkflowError("old_bundle_unverified",
            "The old bundle could not be verified; the entire new package remains pending review.") from error
    review_path = resolve_local_path(request["review_stage_manifest_path"], require_exists=True)
    identity_path = resolve_local_path(request["identity_mapping_path"], require_exists=True)
    dependency_path = resolve_local_path(request["dependency_map_path"], require_exists=True)
    old_job = old["stage"]["job"]["manifest_path"]
    old_review_error = None
    try:
        old_review = load_package_review_stage(review_path, allow_controlled_test=allow_test)
    except WorkflowError as error:
        # A changed approval artifact invalidates the old typed review. It can no longer
        # support inheritance, but it must not prevent a conservative pending comparison.
        # Keep all other refusals (including controlled-test and current quality gates) strict.
        if error.code != "stage_input_changed":
            raise
        old_review = None
        old_review_error = error
    if old_review is not None:
        review_stage = old_review["stage"]
        if review_stage["job"]["manifest_path"] != old_job:
            raise WorkflowError("old_review_job_mismatch", "The accepted review and old bundle must belong to the same registered job.")
        review_inputs = {item["role"]: resolve_local_path(item["path"], require_exists=True)
                         for item in review_stage["manifest"]["inputs"]}
        if review_inputs.get("bundle_stage_manifest") != old_path:
            raise WorkflowError("old_review_bundle_mismatch", "The accepted review must be bound to the requested old bundle stage.")
        submission = old_review["submission"]
        if not old_review["current"] or not old_review["accepted"]:
            raise WorkflowError("old_review_not_accepted", "Only a current accepted package-review submission can provide inherited evidence.")
        if old_review["test_only"] and not allow_test:
            raise WorkflowError("controlled_test_forbidden", "The request must authorize controlled test evidence explicitly.")
    else:
        submission = None
    old_packages = [item for item in old["packages"] if item["stable_id"] == request["old_package_id"]]
    new_packages = [item for item in new["packages"] if item["stable_id"] == request["new_package_id"]]
    if len(old_packages) != 1 or len(new_packages) != 1:
        raise WorkflowError("package_scope_missing", "Each requested package ID must identify exactly one bundle package.")
    old_package, new_package = old_packages[0], new_packages[0]
    if submission is not None and (submission["package_id"] != old_package["stable_id"]
            or submission["package_version"] != old_package["package_version"]
            or submission["scope_items"] != [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                                               for item in old_package["items"]]):
        raise WorkflowError("old_review_scope_mismatch", "The accepted submission must exactly cover the requested old package and item scope.")
    identity_map = load_json(identity_path)
    dependency_map = load_json(dependency_path)
    _document(identity_map, "review_impact_identity_map")
    _document(dependency_map, "review_impact_dependency_map")
    return {"manifest_path": manifest_path, "job": new_job, "old_path": old_path, "new_path": new_path,
            "review_path": review_path, "identity_path": identity_path, "dependency_path": dependency_path,
            "old": old, "new": new, "old_package": old_package, "new_package": new_package,
            "review": old_review, "old_review_error": old_review_error,
            "identity_map": identity_map, "dependency_map": dependency_map, "submission": submission}


def _build_result(request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    loaded = _request_inputs(request)
    old, new = loaded["old"], loaded["new"]
    old_package, new_package = loaded["old_package"], loaded["new_package"]
    identity = loaded["identity_map"]["mappings"]
    dependency_map = loaded["dependency_map"]
    old_items = {item["item_id"]: item for item in old_package["items"]}
    new_items = {item["item_id"]: item for item in new_package["items"]}
    pairs = [(row["old_item_id"], row["new_item_id"]) for row in identity]
    old_mapped = {left for left, _ in pairs}
    new_mapped = {right for _, right in pairs}
    if not old_mapped <= set(old_items) or not new_mapped <= set(new_items):
        raise WorkflowError("item_identity_mapping_invalid", "Identity mappings must reference existing old and new package items.")
    identity_ambiguous = len(old_mapped) != len(pairs) or len(new_mapped) != len(pairs)
    identity_incomplete = old_mapped != set(old_items) or new_mapped != set(new_items)
    identity_complete = not identity_ambiguous and not identity_incomplete
    ids = set(new_items)
    edges = [(row["upstream_item_id"], row["downstream_item_id"])
             for row in dependency_map["dependencies"]]
    if any(left not in ids or right not in ids or left == right for left, right in edges) or len(set(edges)) != len(edges):
        raise WorkflowError("item_dependency_mapping_invalid", "Dependency edges must uniquely reference current new-package item IDs.")

    same_origin = all(old["bundle"].get(key) == new["bundle"].get(key)
                      for key in ("standard_id", "edition", "source_sha256", "input_kind"))
    same_package_context = (old_package["topic"] == new_package["topic"]
                            and old_package.get("exceptions", []) == new_package.get("exceptions", [])
                            and old["quality_epoch"] == new["quality_epoch"]
                            and old["test_only"] == new["test_only"])
    if not same_origin:
        raise WorkflowError("bundle_source_identity_mismatch", "Source identity, standard edition, or input kind changed; no package evidence can be inherited.")
    if not same_package_context:
        raise WorkflowError("package_context_changed", "Package context, exceptions, quality epoch, or test-only identity changed.")

    changed: set[str] = set()
    if identity_complete:
        for old_id, new_id in pairs:
            before, after = old_items[old_id], new_items[new_id]
            before_value = {key: value for key, value in before.items() if key != "item_id"}
            after_value = {key: value for key, value in after.items() if key != "item_id"}
            if before_value != after_value:
                changed.add(new_id)
    dependency_complete = dependency_map["complete"]
    affected = set(changed)
    if identity_complete and dependency_complete:
        progressed = True
        while progressed:
            progressed = False
            for upstream, downstream in edges:
                if upstream in affected and downstream not in affected:
                    affected.add(downstream)
                    progressed = True
    else:
        # An incomplete identity or dependency map cannot establish that any item is unaffected.
        affected = set(ids)
    if loaded["submission"] is not None and loaded["submission"]["test_only"] != old["test_only"]:
        raise WorkflowError("review_evidence_kind_mismatch", "The accepted review and old bundle must share the same test-only identity.")

    inherited = []
    if loaded["old_review_error"] is None and identity_complete and dependency_complete:
        timestamp = loaded["submission"]["submitted_at"]
        reviewer = loaded["submission"]["reviewer_id"]
        for item_id in sorted(ids - affected):
            inherited.append({"item_id": item_id,
                "original_submission_id": loaded["submission"]["submission_id"],
                "original_reviewer_id": reviewer, "original_submitted_at": timestamp,
                "original_job_id": loaded["submission"]["job_id"],
                "original_package_id": loaded["submission"]["package_id"],
                "original_package_version": loaded["submission"]["package_version"],
                "original_scope_sha256": loaded["submission"]["scope_sha256"],
                "original_scope_items": loaded["submission"]["scope_items"],
                "original_decision": loaded["submission"]["decision"],
                "approval_evidence": loaded["submission"]["approval_evidence"],
                "original_review_stage_manifest_path": str(loaded["review_path"]),
                "original_review_stage_manifest_sha256": hash_file(loaded["review_path"]),
                "test_only": loaded["submission"]["test_only"]})
    epoch = new["quality_epoch"]
    test_only = old["test_only"] or new["test_only"] or (loaded["review"] or {}).get("test_only", False)
    uncertainty_reasons = []
    if identity_ambiguous:
        uncertainty_reasons.append("item_identity_mapping_ambiguous")
    if identity_incomplete:
        uncertainty_reasons.append("item_identity_mapping_incomplete")
    if not dependency_complete:
        uncertainty_reasons.append("dependency_scope_incomplete")
    if loaded["old_review_error"] is not None:
        uncertainty_reasons.append("old_review_unverified")
    package_pending = bool(uncertainty_reasons)
    if package_pending:
        affected = set(ids)
    reason_codes = (["item_content_or_scope_changed"] if changed else []) + uncertainty_reasons
    queue_reasons = []
    if identity_ambiguous:
        queue_reasons.append("The item identity mapping is ambiguous; the entire package needs review.")
    if identity_incomplete:
        queue_reasons.append("The item identity mapping is incomplete; the entire package needs review.")
    if not dependency_complete:
        queue_reasons.append("The item dependency map is incomplete; the entire package needs review.")
    if loaded["old_review_error"] is not None:
        queue_reasons.append("The prior package-review evidence could not be verified; the entire new package needs review.")
    if affected and not package_pending:
        queue_reasons.append("Changed and dependent items need review; the new package has no accepted review submission.")
    queue_code = uncertainty_reasons[0] if uncertainty_reasons else ("items_pending_review" if affected else "no_item_changes")
    report = {"schema_version": "1.0", "status": "pending_review" if package_pending else "complete",
        "code": uncertainty_reasons[0] if uncertainty_reasons else "impact_compared",
        "old_package": {"package_id": old_package["stable_id"], "package_version": old_package["package_version"]},
        "new_package": {"package_id": new_package["stable_id"], "package_version": new_package["package_version"]},
        "quality_epoch": epoch, "test_only": test_only,
        "old_evidence_verified": loaded["old_review_error"] is None,
        "changed_item_ids": sorted(changed), "affected_item_ids": sorted(affected),
        "unknown_dependency_scope": not dependency_complete,
        "cache_impact": {"status": "unknown", "persistent_invalidation_executed": False,
                         "global_cache_marking_executed": False},
        "reason_codes": reason_codes}
    queue = {"schema_version": "1.0", "status": "pending_review" if affected else "unchanged_review_scope",
        "code": queue_code,
        "quality_epoch": epoch, "test_only": test_only, "pending_package": package_pending,
        "package_review_status": "pending_review", "pending_item_ids": sorted(affected),
        "pending_exception_ids": [],
        "reasons": queue_reasons}
    evidence = {"schema_version": "1.0", "status": "complete",
        "code": "evidence_referenced" if inherited else "no_verified_evidence",
        "quality_epoch": epoch, "test_only": test_only, "items": inherited}
    for value, schema in ((report, "review_impact_report"), (queue, "review_impact_queue"),
                          (evidence, "review_impact_inherited_evidence")):
        _document(value, schema)
    return report, evidence, queue, loaded


def compare(request_path: Path) -> int:
    request = load_workflow_request(request_path, "review_impact_request")
    resolved_request = resolve_local_path(str(request_path), require_exists=True)
    report, evidence, queue, loaded = _build_result(request)
    job = loaded["job"]
    stage_dir = resolve_workflow_stage_directory(job, request["stage_id"])
    if stage_dir.exists():
        existing = validate_workflow_stage(stage_dir / "stage-manifest.json", expected_stage_type="review_impact_compare",
            required_outputs=set(OUTPUT_NAMES), allow_controlled_test=request["allow_controlled_test"])
        if existing["manifest"].get("request_sha256") != hashlib.sha256(canonical_json(request)).hexdigest():
            raise WorkflowError("stage_request_conflict", "This stage_id is bound to a different review-impact request.")
        load_review_impact_stage(stage_dir / "stage-manifest.json",
            allow_controlled_test=request["allow_controlled_test"])
        return _say("complete", "idempotent", [*map(str, existing["output_paths"].values()),
            str(stage_dir / "stage-manifest.json")])
    output_values = {"impact-report.json": report, "inherited-evidence.json": evidence,
                     "review-queue.json": queue}
    output_bytes = {name: canonical_json(value) for name, value in output_values.items()}
    bindings = [("request", resolved_request), ("job_manifest", loaded["manifest_path"]),
        ("old_bundle_stage_manifest", loaded["old_path"]), ("new_bundle_stage_manifest", loaded["new_path"]),
        ("review_stage_manifest", loaded["review_path"]), ("identity_mapping", loaded["identity_path"]),
        ("dependency_map", loaded["dependency_path"])]
    inputs = [{"role": role, "path": str(path), "sha256": hash_file(path)} for role, path in bindings]
    outputs = [{"path": name, "sha256": hashlib.sha256(data).hexdigest()} for name, data in output_bytes.items()]
    record = build_workflow_stage_record(job=job, stage_id=request["stage_id"],
        stage_type="review_impact_compare", request=request, inputs=inputs, outputs=outputs)
    commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=output_bytes)
    return _say("complete", "impact_compared", [*(str(stage_dir / name) for name in OUTPUT_NAMES),
        str(stage_dir / "stage-manifest.json")])


def load_review_impact_stage(stage_manifest_path: str | Path, *, allow_controlled_test: bool = False) -> dict[str, Any]:
    """Revalidate a comparison stage from its typed inputs and recomputed reports."""
    stage_path = resolve_local_path(str(stage_manifest_path), require_exists=True)
    stage = validate_workflow_stage(stage_path, expected_stage_type="review_impact_compare",
        required_outputs=set(OUTPUT_NAMES), allow_controlled_test=allow_controlled_test)
    if set(stage["output_paths"]) != set(OUTPUT_NAMES):
        raise WorkflowError("review_impact_outputs_invalid",
            "A review-impact comparison stage must contain exactly the three report outputs.")
    roles = {item["role"]: Path(item["path"]) for item in stage["manifest"]["inputs"]}
    required_roles = {"request", "job_manifest", "old_bundle_stage_manifest", "new_bundle_stage_manifest",
                      "review_stage_manifest", "identity_mapping", "dependency_map"}
    if set(roles) != required_roles:
        raise WorkflowError("review_impact_inputs_invalid", "The committed comparison stage has an incomplete input binding.")
    request = load_workflow_request(roles["request"], "review_impact_request")
    if request["allow_controlled_test"] and not allow_controlled_test:
        raise WorkflowError("controlled_test_forbidden", "This consumer has not authorized controlled test evidence.")
    actual = {name: load_json(stage["output_paths"][name]) for name in OUTPUT_NAMES}
    for name, schema in (("impact-report.json", "review_impact_report"),
                         ("inherited-evidence.json", "review_impact_inherited_evidence"),
                         ("review-queue.json", "review_impact_queue")):
        _document(actual[name], schema)
    report, evidence, queue, loaded = _build_result(request)
    if request["stage_id"] != stage["manifest"]["stage_id"] or loaded["manifest_path"] != stage["job"]["manifest_path"]:
        raise WorkflowError("review_impact_stage_binding_mismatch", "The request stage ID or new job differs from the committed comparison stage.")
    expected_bindings = {"request": roles["request"], "job_manifest": loaded["manifest_path"],
        "old_bundle_stage_manifest": loaded["old_path"], "new_bundle_stage_manifest": loaded["new_path"],
        "review_stage_manifest": loaded["review_path"], "identity_mapping": loaded["identity_path"],
        "dependency_map": loaded["dependency_path"]}
    if any(roles[key].resolve() != value.resolve() for key, value in expected_bindings.items()):
        raise WorkflowError("review_impact_stage_binding_mismatch", "Committed input paths differ from the hashed request bindings.")
    expected = {"impact-report.json": report, "inherited-evidence.json": evidence, "review-queue.json": queue}
    if actual != expected or stage["manifest"].get("request_sha256") != hashlib.sha256(canonical_json(request)).hexdigest():
        raise WorkflowError("review_impact_stage_stale", "Committed review-impact outputs no longer match current typed inputs.")
    return {"stage": stage, "impact_report": actual["impact-report.json"],
        "inherited_evidence": actual["inherited-evidence.json"], "review_queue": actual["review-queue.json"],
        "test_only": report["test_only"], "current": True}


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    compare_parser = sub.add_parser("compare")
    compare_parser.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        path = resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd() / args.request), require_exists=True)
        return compare(path)
    except WorkflowError as error:
        if any(part in error.code for part in ("quality_paused", "control_chain", "controlled_test_forbidden",
                                                "old_bundle_unverified")):
            return _say("blocked", error.code, next_steps=[str(error)])
        status = "conflict" if any(part in error.code for part in ("conflict", "mismatch", "stale", "changed", "scope", "duplicate")) else "rejected"
        return _say(status, error.code, next_steps=[str(error)])
    except ContractError as error:
        return _say("rejected", error.code)
    except (OSError, ValueError, KeyError, TypeError, StopIteration):
        return _say("rejected", "filesystem_or_manifest_error")


if __name__ == "__main__":
    raise SystemExit(main())
