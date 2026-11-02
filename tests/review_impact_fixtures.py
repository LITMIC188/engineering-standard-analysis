"""Public-CLI synthetic fixtures for review-impact comparisons."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

from tests.package_review_fixtures import ROOT, build_package_review_bundle


def _run(script: str, *args: str) -> dict:
    result = subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "scripts" / script), *args],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return json.loads(result.stdout)


def create_accepted_two_item_comparison(root: Path) -> dict[str, Path | dict]:
    """Build same-job old/new bundles and a current accepted package review."""
    root = root.resolve()
    paths = build_package_review_bundle(root, suffix="impact", second_item=True)
    manifest, old_bundle = paths["manifest"], paths["bundle_stage"]
    bundle = json.loads((old_bundle.parent / "bundle-manifest.json").read_text(encoding="utf-8"))
    package = bundle["packages"][0]
    assert len(package["items"]) == 2

    from tests import test_review_vault_cli as rv_tests
    rv = rv_tests.ReviewVaultCliTests()
    apply_request = rv.review_request(root, manifest, old_bundle, paths["policy"], paths["review_root"],
                                      stage_id="impact-review-apply", allow_write=True)
    apply_code, applied = rv.controlled_invoke("apply", apply_request, paths["review_root"])
    if (apply_code, applied.get("status"), applied.get("code")) != (0, "complete", "apply_complete"):
        raise AssertionError(f"controlled review-vault apply failed: {applied}")

    material = paths["review_root"] / "audit-packages" / "impact-accept"
    material.mkdir(parents=True)
    authority, evidence = material / "authority.txt", material / "approval-note.txt"
    authority.write_text("Synthetic authorization for controlled test.\n", encoding="utf-8")
    evidence.write_text("Synthetic accepted package evidence for controlled test.\n", encoding="utf-8")
    scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                   for item in package["items"]]
    scope = {"package_id": package["stable_id"], "package_version": package["package_version"],
             "items": scope_items}
    reviewer_id = "synthetic-impact-reviewer"
    decision = {
        "schema_version": "1.0", "submission_id": "impact-accepted-001",
        "reviewer_id": reviewer_id, "submitted_at": "2026-10-28T12:00:00+00:00",
        "job_id": bundle["job_id"], "input_identity": bundle["input_identity"],
        "standard_id": bundle["standard_id"], "edition": bundle["edition"],
        "source_sha256": bundle["source_sha256"], "package_id": package["stable_id"],
        "package_version": package["package_version"], "topic": package["topic"],
        "scope_items": scope_items,
        "scope_sha256": hashlib.sha256((json.dumps(scope, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")) + "\n").encode("utf-8")).hexdigest(),
        "quality_epoch": bundle["quality_epoch"],
        "exception_dispositions": [{"exception_id": item["exception_id"],
            "content_sha256": item["content_sha256"], "disposition": "accept"}
            for item in package["exceptions"]],
        "decision": "accept", "reviewer_roles": ["package_review", "engineering_review"],
        "approval_evidence": [{"path": "audit-packages/impact-accept/approval-note.txt",
            "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}],
        "evidence_kind": "test_only",
    }
    config = {"schema_version": "1.0", "reviewer_id": reviewer_id,
        "display_name": "Synthetic impact reviewer", "evidence_kind": "test_only",
        "authorized_roles": ["package_review", "engineering_review"],
        "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
            "topic": package["topic"], "package_id": package["stable_id"]},
        "required_extra_roles": ["engineering_review"],
        "config_evidence": [{"path": "audit-packages/impact-accept/authority.txt",
            "sha256": hashlib.sha256(authority.read_bytes()).hexdigest()}]}
    decision_path, config_path = material / "decision.json", material / "reviewer-config.json"
    decision_path.write_text(json.dumps(decision), encoding="utf-8")
    config_path.write_text(json.dumps(config), encoding="utf-8")

    verify_request = rv.review_request(root, manifest, old_bundle, paths["policy"], paths["review_root"],
                                       stage_id="impact-review-verify")
    verify_doc = json.loads(verify_request.read_text(encoding="utf-8"))
    verify_doc["transaction_stage_manifest_path"] = str(
        manifest.parent / "workflow-stages" / "impact-review-apply" / "stage-manifest.json")
    verify_doc["decision_relative_paths"] = ["impact-accept/decision.json",
        "impact-accept/reviewer-config.json", "impact-accept/authority.txt", "impact-accept/approval-note.txt"]
    verify_request.write_text(json.dumps(verify_doc), encoding="utf-8")
    verify_code, verified = rv.controlled_invoke("verify", verify_request, paths["review_root"])
    if (verify_code, verified.get("status"), verified.get("code")) != (0, "complete", "verify_complete"):
        raise AssertionError(f"controlled review-vault verify failed: {verified}")

    submit_request = root / "impact-submit-request.json"
    submit_request.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "impact-review-submit", "bundle_stage_manifest_path": str(old_bundle),
        "review_vault_verify_stage_manifest_path": str(
            manifest.parent / "workflow-stages" / "impact-review-verify" / "stage-manifest.json"),
        "decision_path": str(decision_path), "reviewer_config_path": str(config_path),
        "allow_controlled_test": True}), encoding="utf-8")
    _run("package_review.py", "submit", "--request", str(submit_request))
    review_stage = manifest.parent / "workflow-stages" / "impact-review-submit" / "stage-manifest.json"

    # Re-export/import requirements through the public CLI for the same registered job.
    article_doc = json.loads(paths["articles_stage"].read_text(encoding="utf-8"))
    article_inputs = {entry["role"]: Path(entry["path"]) for entry in article_doc["inputs"]}
    candidate = article_inputs["candidate_stage_manifest"]
    source_review = manifest.parent / "source-stages" / "review-001" / "stage-manifest.json"
    source_advance = manifest.parent / "source-stages" / "advance-001" / "stage-manifest.json"
    audit = __import__("tests.test_audit_bundle_cli", fromlist=["AuditBundleCliTests"]).AuditBundleCliTests()
    _, articles, changed_requirements, changed_sampling = audit.prepare_bundle_inputs(
        root, suffix="-impact-new", field_value="changed-A-only",
        source_inputs=(manifest, candidate, source_review, paths["articles_stage"]),
        source_advance_path=source_advance, applicability_value="applicable",
        second_item=True, requirement_level_value="mandatory", risk_tier_value="engineering")
    old_package = package
    new_req_doc = json.loads((changed_requirements.parent / "requirements.json").read_text(encoding="utf-8"))
    assert new_req_doc
    render_request = root / "impact-new-bundle-request.json"
    render_doc = {"schema_version": "1.0", "manifest_path": str(manifest),
        "stage_id": "impact-new-bundle", "articles_stage_manifest_path": str(articles),
        "requirements_stage_manifest_paths": [str(changed_requirements)],
        "sampling_stage_manifest_path": str(changed_sampling),
        "reference_stage_manifest_paths": [str(paths["reference_stage"])], "allow_controlled_test": True}
    if paths["semantic_stage"] is not None:
        render_doc["semantic_stage_manifest_paths"] = [str(paths["semantic_stage"])]
    render_request.write_text(json.dumps(render_doc), encoding="utf-8")
    _run("audit_bundle.py", "render", "--request", str(render_request))
    new_bundle = manifest.parent / "workflow-stages" / "impact-new-bundle" / "stage-manifest.json"

    old_ledger = manifest.parent / "workflow-stages" / "impact-review-submit" / "ledger.json"
    return {"manifest": manifest, "old_bundle": old_bundle, "new_bundle": new_bundle,
            "review_stage": review_stage, "old_ledger": old_ledger, "old_package": old_package,
            "new_package": json.loads((new_bundle.parent / "bundle-manifest.json").read_text(encoding="utf-8"))["packages"][0],
            "old_submission": json.loads((review_stage.parent / "submission.json").read_text(encoding="utf-8")),
            "approval_evidence_material": evidence,
            "root": root}


def write_compare_request(paths: dict[str, Path | dict], *, stage_id: str,
                          dependencies: list[dict[str, str]] | None = None,
                          dependency_complete: bool = True) -> Path:
    """Write an explicit complete identity/dependency request for the public CLI."""
    root = paths["root"]
    old_package, new_package = paths["old_package"], paths["new_package"]
    assert isinstance(root, Path) and isinstance(old_package, dict) and isinstance(new_package, dict)
    old_ids = {item["item_id"] for item in old_package["items"]}
    new_ids = {item["item_id"] for item in new_package["items"]}
    if old_ids != new_ids:
        raise AssertionError("This fixture expects exact stable item IDs across its old and new bundles.")
    identity_path = root / f"{stage_id}-identity-map.json"
    identity_path.write_text(json.dumps({"schema_version": "1.0", "mappings": [
        {"old_item_id": item_id, "new_item_id": item_id} for item_id in sorted(old_ids)]}), encoding="utf-8")
    dependency_path = root / f"{stage_id}-dependency-map.json"
    dependency_path.write_text(json.dumps({"schema_version": "1.0", "complete": dependency_complete,
        "dependencies": dependencies or []}), encoding="utf-8")
    request_path = root / f"{stage_id}-request.json"
    request_path.write_text(json.dumps({"schema_version": "1.0", "manifest_path": str(paths["manifest"]),
        "stage_id": stage_id, "old_bundle_stage_manifest_path": str(paths["old_bundle"]),
        "new_bundle_stage_manifest_path": str(paths["new_bundle"]),
        "old_package_id": old_package["stable_id"], "new_package_id": new_package["stable_id"],
        "review_stage_manifest_path": str(paths["review_stage"]),
        "identity_mapping_path": str(identity_path), "dependency_map_path": str(dependency_path),
        "allow_controlled_test": True}), encoding="utf-8")
    return request_path
