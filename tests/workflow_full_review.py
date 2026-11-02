"""Test-only bundle, Vault acceptance, and changed-requirement impact workflow."""

from __future__ import annotations

import hashlib
import json
import copy
from pathlib import Path
from typing import Any

from tests.workflow_full_driver import Scenario, canonical, digest, node, ref
from tests.workflow_full_model import write_model_result
from tests.workflow_integration_fixtures import write_fake_obsidian


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _phase(ctx: Scenario, name: str, nodes: list[dict]) -> dict:
    return ctx.phase(name, nodes)[1]


def _stage(ctx: Scenario, response: dict, node_id: str) -> Path:
    return ctx.output(response, node_id)


def _bundle(ctx: Scenario, core: dict, reference_stage: Path, requirements_stage: Path,
            name: str) -> Path:
    request = ctx.request(name, articles_stage_manifest_path=str(core["articles_stage"]),
        requirements_stage_manifest_paths=[str(requirements_stage)],
        sampling_stage_manifest_path=str(core["source_sampling_stage"]),
        reference_stage_manifest_paths=[str(reference_stage)], allow_controlled_test=True)
    if core.get("semantic_stage") is not None:
        request["semantic_stage_manifest_paths"] = [str(core["semantic_stage"])]
    response = _phase(ctx, name, [node("bundle", "audit_bundle_render", request)])
    return _stage(ctx, response, "bundle")


def _changed_requirements(ctx: Scenario, core: dict) -> Path:
    """Export/import one source-backed changed requirement through workflow."""
    task_path = ctx.assets_dir / "impact-requirements-task.json"
    result_path = ctx.assets_dir / "impact-requirements-result.json"
    candidate = _json(Path(core["candidate_stage"]).parent / "candidates.json")
    block_ids = [item["block_id"] for item in candidate["blocks"]]
    export = ctx.request("impact-requirements-export",
        source_advance_manifest_path=str(core["advance_stage"]),
        candidate_stage_manifest_path=str(core["candidate_stage"]), block_ids=block_ids,
        task_id=ctx.stage("impact-requirements-task"), task_kind="requirements", source_mode="ready",
        expected_producer={"model": "fixture-model", "effort": "medium", "role": "extractor"},
        allow_controlled_test=True)
    imp = ctx.request("impact-requirements-import",
        task_stage_manifest_path=str(core["candidate_stage"]), result_path=str(result_path),
        attempt_id=ctx.stage("impact-requirements-attempt"), allow_controlled_test=True)
    phase_request, waiting = ctx.phase("impact-requirements", [
        node("export", "requirements_export", export),
        node("import", "requirements_import", imp, depends=("export",),
             refs=(ref("task_stage_manifest_path", "export"),)),
    ], expected_exit=2, expected_status="waiting_model")
    task_path.write_bytes(ctx.output(waiting, "export", "task.json").read_bytes())
    task = _json(task_path)
    current = _json(Path(core["requirements_stage"]).parent / "requirements.json")
    row_fields = ("block_id", "source_spans", "summary", "requirement_level", "applicability",
                  "fields", "conditions", "exceptions", "risk_tier", "rationale", "topic_id", "test_item_ids")
    rows = [{key: copy.deepcopy(item[key]) for key in row_fields if key in item}
            for item in current["requirements"]]
    if not rows:
        raise AssertionError("Impact comparison needs at least one source-backed requirement.")
    rows[0]["summary"] += " [controlled impact revision]"
    model_result = write_model_result(ctx, task, {"requirements": rows}, "impact-requirements")
    result_path.write_bytes(model_result.read_bytes())
    complete = ctx.invoke("resume", phase_request)
    return _stage(ctx, complete, "import")


def build_review(ctx: Scenario, core: dict[str, Any], reference_stage: Path) -> dict[str, Any]:
    """Run final bundle, controlled Vault review, package status, and impact compare."""
    bundle_stage = _bundle(ctx, core, reference_stage, Path(core["requirements_stage"]), "final-bundle")
    bundle = _json(bundle_stage.parent / "bundle-manifest.json")
    package = bundle["packages"][0]
    review_root = ctx.vault_root
    fake_root = ctx.assets_dir / "fake-obsidian"
    fake_root.mkdir(parents=True, exist_ok=True)
    executable, _ = write_fake_obsidian(fake_root, review_root, "Controlled Review")
    def vault_request(stage: str, allow_write: bool, **extra: Any) -> dict:
        return ctx.request(stage, bundle_stage_manifest_path=str(bundle_stage),
            policy_path=str(ctx.policy_path), review_vault_root=str(review_root),
            target_scope="audit-packages", vault_name="Controlled Review",
            obsidian_executable=str(executable), allow_write=allow_write,
            allow_controlled_test=True, **extra)

    plan = vault_request("review-vault-plan", False)
    apply = vault_request("review-vault-apply", True)
    vault_response = _phase(ctx, "review-vault", [
        node("plan", "review_vault_plan", plan),
        node("apply", "review_vault_apply", apply),
    ])
    plan_stage = _stage(ctx, vault_response, "plan")
    apply_stage = _stage(ctx, vault_response, "apply")
    transaction = _json(apply_stage.parent / "transaction-manifest.json")
    if not transaction.get("test_only") or transaction.get("state") != "committed":
        raise AssertionError("Controlled Vault apply did not commit a test-only transaction.")
    for item in transaction["files"]:
        target = review_root / Path(*item["path"].split("/"))
        if not target.is_file() or digest(target) != item["sha256"]:
            raise AssertionError(f"Vault file failed actual-byte verification: {target}")

    package_dir = review_root / "audit-packages" / "review"
    package_dir.mkdir(parents=True, exist_ok=True)
    authority = package_dir / "authority.txt"
    approval = package_dir / "approval.txt"
    authority.write_text("Synthetic authority fixture; test_only.\n", encoding="utf-8")
    approval.write_text("Synthetic package decision fixture; test_only.\n", encoding="utf-8")
    scope_items = [{"item_id": item["item_id"], "content_sha256": item["content_sha256"]}
                   for item in package["items"]]
    scope = {"package_id": package["stable_id"], "package_version": package["package_version"],
             "items": scope_items}
    decision = {"schema_version": "1.0", "submission_id": ctx.stage("submission"),
        "reviewer_id": "synthetic-workflow-reviewer", "submitted_at": "2026-10-30T12:00:00+00:00",
        **{key: bundle[key] for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256")},
        "package_id": package["stable_id"], "package_version": package["package_version"],
        "topic": package["topic"], "scope_items": scope_items,
        "scope_sha256": hashlib.sha256(canonical(scope)).hexdigest(),
        "quality_epoch": bundle["quality_epoch"],
        "exception_dispositions": [{"exception_id": item["exception_id"],
            "content_sha256": item["content_sha256"], "disposition": "accept"}
            for item in package["exceptions"]], "decision": "accept",
        "reviewer_roles": ["package_review", "engineering_review"],
        "approval_evidence": [{"path": "audit-packages/review/approval.txt", "sha256": digest(approval)}],
        "evidence_kind": "test_only"}
    config = {"schema_version": "1.0", "reviewer_id": decision["reviewer_id"],
        "display_name": "Synthetic workflow reviewer", "evidence_kind": "test_only",
        "authorized_roles": decision["reviewer_roles"], "required_extra_roles": ["engineering_review"],
        "authorized_scope": {"standard_id": bundle["standard_id"], "edition": bundle["edition"],
            "topic": package["topic"], "package_id": package["stable_id"]},
        "config_evidence": [{"path": "audit-packages/review/authority.txt", "sha256": digest(authority)}]}
    decision_path, config_path = package_dir / "decision.json", package_dir / "config.json"
    decision_path.write_bytes(canonical(decision)); config_path.write_bytes(canonical(config))
    verify_request = vault_request("review-vault-verify", False,
        transaction_stage_manifest_path=str(apply_stage),
        decision_relative_paths=["review/decision.json", "review/config.json",
            "review/authority.txt", "review/approval.txt"])
    verified = _phase(ctx, "review-vault-verify", [node("verify", "review_vault_verify", verify_request)])
    verify_stage = _stage(ctx, verified, "verify")
    submit_request = ctx.request("package-review-submit", bundle_stage_manifest_path=str(bundle_stage),
        review_vault_verify_stage_manifest_path=str(verify_stage), decision_path=str(decision_path),
        reviewer_config_path=str(config_path), allow_controlled_test=True)
    submission = _phase(ctx, "package-review-submit", [
        node("submit", "package_review_submit", submit_request),
        node("status", "package_review_status", submit_request, depends=("submit",)),
    ])
    submit_stage, status_stage = _stage(ctx, submission, "submit"), _stage(ctx, submission, "status")

    changed_req = _changed_requirements(ctx, core)
    new_bundle = _bundle(ctx, core, reference_stage, changed_req, "impact-bundle")
    old_package = package
    new_doc = _json(new_bundle.parent / "bundle-manifest.json")
    new_package = new_doc["packages"][0]
    old_ids, new_ids = {i["item_id"] for i in old_package["items"]}, {i["item_id"] for i in new_package["items"]}
    if old_ids != new_ids:
        raise AssertionError("Impact fixture requires stable IDs for every bundle item.")
    identity_path = ctx.store("impact-identity-map.json", {"schema_version": "1.0", "mappings": [
        {"old_item_id": item, "new_item_id": item} for item in sorted(old_ids)]})
    dependency_path = ctx.store("impact-dependency-map.json", {"schema_version": "1.0",
        "complete": True, "dependencies": []})
    compare = ctx.request("impact-compare", old_bundle_stage_manifest_path=str(bundle_stage),
        new_bundle_stage_manifest_path=str(new_bundle), old_package_id=old_package["stable_id"],
        new_package_id=new_package["stable_id"], review_stage_manifest_path=str(submit_stage),
        identity_mapping_path=str(identity_path), dependency_map_path=str(dependency_path),
        allow_controlled_test=True)
    impact_response = _phase(ctx, "impact-compare", [node("compare", "review_impact_compare", compare)])
    impact_stage = _stage(ctx, impact_response, "compare")
    report_path = impact_stage.parent / "impact-report.json"
    queue_path = impact_stage.parent / "review-queue.json"
    inherited_path = impact_stage.parent / "inherited-evidence.json"
    report = _json(report_path)
    if report.get("test_only") is not True:
        raise AssertionError("Impact comparison must remain explicitly test_only.")
    return {"bundle_stage": bundle_stage, "vault_plan_stage": plan_stage,
        "vault_apply_stage": apply_stage, "vault_verify_stage": verify_stage,
        "package_submit_stage": submit_stage, "package_status_stage": status_stage,
        "impact_bundle_stage": new_bundle, "impact_compare_stage": impact_stage,
        "review_root": review_root,
        "review_materials": {"decision": decision_path, "config": config_path,
                             "authority": authority, "approval": approval},
        "changed_requirements_stage": changed_req, "impact_report_path": report_path,
        "review_queue_path": queue_path, "inherited_evidence_path": inherited_path,
        "package_id": package["stable_id"], "package_scope_items": scope_items}
