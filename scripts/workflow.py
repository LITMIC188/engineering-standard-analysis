"""Run a fixed, source-bound workflow DAG through the public local CLIs."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import sys
import time
from typing import Any

from job_contract import (
    ContractError,
    canonical_json,
    hash_file,
    is_link_or_reparse,
    is_within,
    load_json,
    paths_overlap,
    resolve_local_path,
    validate_job_manifest,
    validate_policy,
)
from workflow_contract import (WorkflowError, load_workflow_request, validate_workflow_document,
                               validate_workflow_stage)


EXIT = {"complete": 0, "pending": 0, "waiting_model": 2, "waiting_human": 2,
        "blocked": 2, "failed": 3, "stale": 4, "rejected": 3}
STATES = {"pending", "running", "complete", "waiting_model", "waiting_human", "failed", "blocked", "stale"}


# command_kind -> fixed script, subcommand, request schema, output/validator family.
ADAPTERS: dict[str, tuple[str, str | None, str, str]] = {
    "register_pdf": ("job_preflight.py", "register", "job_preflight_request", "registration"),
    "source_text": ("source_text.py", None, "source_text_request", "source_text"),
    "source_ocr": ("source_ocr.py", None, "source_ocr_request", "source_ocr"),
    "source_review": ("source_review.py", None, "source_review_request", "source_review"),
    "source_advance": ("source_advance.py", "advance", "source_advance_request", "source_advance"),
    "source_advance_validate": ("source_advance.py", "validate", "source_advance_validate_request", "source_advance_validate"),
    "translation_export": ("workflow_task.py", "export", "workflow_export_request", "task_export"),
    "translation_import": ("workflow_task.py", "import", "workflow_import_request", "task_import"),
    "requirements_export": ("requirements_draft.py", "export", "requirements_draft_export_request", "requirements_export"),
    "requirements_import": ("requirements_draft.py", "import", "requirements_draft_import_request", "requirements_import"),
    "articles_build": ("draft_articles.py", "build", "draft_articles_request", "articles"),
    "semantic_export": ("semantic_review.py", "export", "semantic_review_export_request", "semantic_export"),
    "semantic_import": ("semantic_review.py", "import", "semantic_review_import_request", "semantic_import"),
    "sampling_plan": ("sampling.py", "plan", "sampling_request", "sampling"),
    "reference_check": ("reference_check.py", "check", "reference_check_request", "reference"),
    "audit_bundle_render": ("audit_bundle.py", "render", "audit_bundle_request", "audit_bundle"),
    "historical_import": ("historical_import.py", "import", "historical_import_request", "historical"),
    "activity_report": ("activity.py", "report", "activity_report_request", "activity_report"),
    "goldset_export": ("goldset.py", "export", "goldset_export_request", "goldset_export"),
    "goldset_freeze": ("goldset.py", "freeze", "goldset_freeze_request", "goldset_freeze"),
    "goldset_evaluate": ("goldset.py", "evaluate", "goldset_evaluate_request", "goldset_evaluate"),
    "quality_record": ("quality_control.py", "record", "quality_control_record_request", "quality_record"),
    "quality_status": ("quality_control.py", "status", "quality_control_status_request", "quality_status"),
    "review_vault_plan": ("review_vault.py", "plan", "review_vault_request", "review_vault_plan"),
    "review_vault_apply": ("review_vault.py", "apply", "review_vault_request", "review_vault_apply"),
    "review_vault_verify": ("review_vault.py", "verify", "review_vault_request", "review_vault_verify"),
    "review_vault_rollback": ("review_vault.py", "rollback", "review_vault_request", "review_vault_rollback"),
    "package_review_submit": ("package_review.py", "submit", "package_review_request", "package_review_submit"),
    "package_review_status": ("package_review.py", "status", "package_review_request", "package_review_status"),
    "workflow_cache_inspect": ("workflow_cache.py", "inspect", "workflow_request", "workflow_cache_inspect"),
    "quality_recheck": ("quality_control.py", "recheck", "quality_control_recheck_request", "quality_recheck"),
    "quality_resume": ("quality_control.py", "resume", "quality_control_resume_request", "quality_resume"),
    "review_impact_compare": ("review_impact.py", "compare", "review_impact_request", "review_impact_compare"),
    "activity_record": ("activity.py", "record", "workflow_activity_record_request", "activity_record"),
}
UNAVAILABLE: set[str] = set()

STAGE_TYPES = {
    "task_export": "task_export", "task_import": "task_import",
    "requirements_export": "requirements_export", "requirements_import": "requirements_import",
    "articles": "draft_articles", "semantic_export": "semantic_export", "semantic_import": "semantic_import",
    "sampling": "sampling", "reference": "reference_check", "audit_bundle": "audit_bundle",
    "historical": "historical_import",
    "goldset_export": "goldset_export", "goldset_freeze": "goldset_freeze", "goldset_evaluate": "goldset_evaluate",
    "review_vault_plan": "review_vault_plan", "review_vault_apply": "review_vault_apply",
    "review_vault_verify": "review_vault_verify", "review_vault_rollback": "review_vault_rollback",
    "package_review_submit": "package_review_submit", "package_review_status": "package_review_submit",
    "quality_recheck": "quality_recheck",
    "review_impact_compare": "review_impact_compare",
}
SOURCE_STAGE_TYPES = {"source_text": "source_text", "source_ocr": "source_ocr", "source_review": "source_review",
                      "source_advance": "source_advance"}


class WorkflowFailure(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _validate_review_vault_plan_snapshot(request: dict[str, Any], node_record: dict[str, Any],
                                         manifest_path: Path, typed: dict[str, Any]) -> None:
    """Validate the immutable plan snapshot against its current typed inputs.

    A plan records the Vault's state when planning ran. Its create/same actions
    are historical evidence, so later apply writes do not invalidate that plan.
    Current bundle and policy identity remain live validation requirements.
    """
    request_path = resolve_local_path(str(node_record.get("request_path", "")), require_exists=True)
    if not request_path.is_file() or _sha(canonical_json(load_json(request_path))) != node_record.get("request_sha256"):
        raise WorkflowFailure("completed_request_changed")
    if (typed["manifest"].get("stage_id") != request.get("stage_id")
            or typed["manifest"].get("request_sha256") != _sha(canonical_json(request))):
        raise WorkflowFailure("review_vault_plan_request_mismatch")
    if request.get("allow_write") is not False or type(request.get("allow_controlled_test")) is not bool:
        raise WorkflowFailure("review_vault_plan_authorization_mismatch")

    from audit_bundle import load_bundle_stage

    bundle_path = resolve_local_path(request["bundle_stage_manifest_path"], require_exists=True)
    bundle = load_bundle_stage(bundle_path, allow_controlled_test=request["allow_controlled_test"])
    job_info = validate_job_manifest(manifest_path)
    job_manifest = job_info["manifest"]
    if request["allow_controlled_test"] and bundle["input_kind"] != "synthetic":
        raise WorkflowFailure("controlled_test_forbidden")
    if (resolve_local_path(request["manifest_path"], require_exists=True) != manifest_path
            or bundle["stage"]["job"]["manifest_path"] != manifest_path
            or resolve_local_path(request["policy_path"], require_exists=True)
            != resolve_local_path(job_manifest["policy_path"], require_exists=True)):
        raise WorkflowFailure("review_vault_plan_input_identity_mismatch")

    expected_inputs = {
        "request": request_path,
        "job_manifest": manifest_path,
        "bundle_stage_manifest": bundle_path,
        "job_policy": resolve_local_path(request["policy_path"], require_exists=True),
    }
    actual_inputs = {item["role"]: resolve_local_path(item["path"], require_exists=True)
                     for item in typed["manifest"]["inputs"]}
    if actual_inputs != expected_inputs:
        raise WorkflowFailure("review_vault_plan_inputs_mismatch")
    if set(typed["output_paths"]) != {"plan-report.json"}:
        raise WorkflowFailure("review_vault_plan_outputs_mismatch")

    policy = load_json(resolve_local_path(request["policy_path"], require_exists=True))
    roots = validate_policy(policy)
    review_root = resolve_local_path(request["review_vault_root"], require_exists=True)
    if (not review_root.is_dir()
            or not any(os.path.normcase(str(review_root)) == os.path.normcase(str(root))
                       for root in roots["review_vault_roots"])):
        raise WorkflowFailure("review_root_not_allowed")
    source_dir = resolve_local_path(job_manifest["source_pdf"], require_exists=True).parent
    if paths_overlap(review_root, source_dir):
        raise WorkflowFailure("review_root_overlap")

    raw_scope = request.get("target_scope")
    scope = PurePosixPath(raw_scope) if isinstance(raw_scope, str) else PurePosixPath(".")
    windows_scope = PureWindowsPath(raw_scope) if isinstance(raw_scope, str) else PureWindowsPath(".")
    if (not isinstance(raw_scope, str) or not raw_scope or "\\" in raw_scope or ":" in raw_scope
            or scope.is_absolute() or windows_scope.is_absolute() or windows_scope.drive
            or any(part in {"", ".", ".."} for part in scope.parts)
            or any(part.endswith((".", " ")) or part.split(".", 1)[0].upper()
                   in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                       *(f"LPT{i}" for i in range(1, 10))} for part in scope.parts)):
        raise WorkflowFailure("unsafe_review_vault_scope")
    target_dir = resolve_local_path(str(review_root.joinpath(*scope.parts)))
    if not is_within(target_dir, review_root):
        raise WorkflowFailure("path_outside_review_root")
    if target_dir.exists() and not target_dir.is_dir():
        raise WorkflowFailure("target_scope_conflict")

    report_path = typed["output_paths"].get("plan-report.json")
    if report_path is None:
        raise WorkflowFailure("typed_output_missing")
    report = load_json(report_path)
    validate_workflow_document(report, "review_vault_report")
    expected_test_only = bool(bundle["test_only"] or request["allow_controlled_test"])
    if (type(request.get("allow_controlled_test")) is not bool
            or type(report.get("test_only")) is not bool
            or report.get("command") != "plan" or report.get("status") != "complete"
            or report.get("code") != "plan_ready"
            or report.get("job_id") != job_manifest["job_id"]
            or report.get("stage_id") != request["stage_id"]
            or report.get("review_vault_root") != str(review_root)
            or report.get("target_scope") != scope.as_posix()
            or report.get("bundle_stage_manifest_path") != str(bundle_path)
            or report.get("test_only") is not expected_test_only
            or report.get("user_materials") != []):
        raise WorkflowFailure("review_vault_plan_report_mismatch")

    expected_files: dict[str, tuple[str, str]] = {}
    casefolded_destinations: set[str] = set()
    for source_relative, source_path in bundle["files"].items():
        if not source_relative.startswith("staging/"):
            continue
        staging_relative = PurePosixPath(source_relative[len("staging/"):])
        if (staging_relative.is_absolute() or not staging_relative.parts
                or any(part in {"", ".", ".."} for part in staging_relative.parts)):
            raise WorkflowFailure("unsafe_bundle_file")
        destination = (scope / staging_relative).as_posix()
        if destination.casefold() in casefolded_destinations:
            raise WorkflowFailure("review_vault_plan_file_set_mismatch")
        casefolded_destinations.add(destination.casefold())
        resolved_source = resolve_local_path(str(source_path), require_exists=True)
        expected_files[destination] = (str(resolved_source), hash_file(resolved_source))
    if not expected_files:
        raise WorkflowFailure("review_vault_plan_file_set_mismatch")
    rows = report["files"]
    reported_paths = [row["path"] for row in rows]
    if len(reported_paths) != len(set(reported_paths)) or set(reported_paths) != set(expected_files):
        raise WorkflowFailure("review_vault_plan_file_set_mismatch")
    for row in rows:
        source, digest = expected_files[row["path"]]
        action = row["action"]
        before = row["before_sha256"]
        if (row["source_path"] != source or row["sha256"] != digest
                or action not in {"create", "same"}
                or (action == "create" and before is not None)
                or (action == "same" and before != digest)):
            raise WorkflowFailure("review_vault_plan_file_snapshot_mismatch")


def _validate_review_vault_rollback_snapshot(request: dict[str, Any], node_record: dict[str, Any],
                                             manifest_path: Path, typed: dict[str, Any]) -> None:
    """Validate rollback outputs without invoking the mutating rollback CLI again."""
    if set(typed["output_paths"]) != {"rollback-report.json"}:
        raise WorkflowFailure("review_vault_rollback_outputs_mismatch")
    report = load_json(typed["output_paths"]["rollback-report.json"])
    validate_workflow_document(report, "review_vault_report")
    if (type(report.get("test_only")) is not bool
            or report.get("command") != "rollback" or report.get("status") != "complete"
            or report.get("code") != "rollback_complete" or report.get("user_materials") != []
            or report.get("next_steps") != []):
        raise WorkflowFailure("review_vault_rollback_report_invalid")

    request_path = resolve_local_path(str(node_record.get("request_path", "")), require_exists=True)
    saved_request = load_workflow_request(request_path, "review_vault_request")
    if (_sha(canonical_json(saved_request)) != node_record.get("request_sha256")
            or saved_request != request):
        raise WorkflowFailure("completed_request_changed")
    if (typed["manifest"].get("stage_id") != request.get("stage_id")
            or typed["manifest"].get("request_sha256") != _sha(canonical_json(request))
            or request.get("allow_write") is not True
            or type(request.get("allow_controlled_test")) is not bool):
        raise WorkflowFailure("review_vault_rollback_request_mismatch")

    transaction_stage_path = resolve_local_path(request["transaction_stage_manifest_path"], require_exists=True)
    import review_vault

    try:
        loaded = review_vault.load_review_vault_transaction(
            transaction_stage_path, allow_controlled_test=request["allow_controlled_test"])
    except review_vault.ReviewVaultError as error:
        raise WorkflowFailure(error.code, str(error)) from error
    transaction = loaded["transaction"]
    apply_stage = loaded["stage"]["manifest"]
    apply_inputs = {item["role"]: resolve_local_path(item["path"], require_exists=True)
                    for item in apply_stage["inputs"]}
    apply_request_path = apply_inputs.get("request")
    if apply_request_path is None:
        raise WorkflowFailure("review_vault_rollback_transaction_request_missing")
    apply_request = load_workflow_request(apply_request_path, "review_vault_request")

    request_path_inputs = {item["role"]: resolve_local_path(item["path"], require_exists=True)
                           for item in typed["manifest"]["inputs"]}
    expected_inputs = {
        "request": request_path,
        "job_manifest": manifest_path,
        "bundle_stage_manifest": resolve_local_path(request["bundle_stage_manifest_path"], require_exists=True),
        "job_policy": resolve_local_path(request["policy_path"], require_exists=True),
        "transaction_manifest": loaded["transaction_path"],
    }
    if request_path_inputs != expected_inputs:
        raise WorkflowFailure("review_vault_rollback_inputs_mismatch")

    if (apply_stage.get("stage_type") != "review_vault_apply"
            or apply_request.get("allow_write") is not True
            or apply_stage.get("job_id") != typed["manifest"].get("job_id")):
        raise WorkflowFailure("review_vault_rollback_transaction_request_mismatch")
    if (resolve_local_path(request["manifest_path"], require_exists=True)
            != loaded["stage"]["job"]["manifest_path"]
            or resolve_local_path(request["bundle_stage_manifest_path"], require_exists=True)
            != resolve_local_path(transaction["bundle_stage_manifest_path"], require_exists=True)
            or resolve_local_path(request["policy_path"], require_exists=True)
            != resolve_local_path(apply_request["policy_path"], require_exists=True)
            or resolve_local_path(request["review_vault_root"], require_exists=True)
            != resolve_local_path(transaction["review_vault_root"], require_exists=True)
            or request.get("target_scope") != transaction.get("target_scope")):
        raise WorkflowFailure("review_vault_rollback_transaction_request_mismatch")

    raw_scope = request.get("target_scope")
    scope = PurePosixPath(raw_scope) if isinstance(raw_scope, str) else PurePosixPath(".")
    windows_scope = PureWindowsPath(raw_scope) if isinstance(raw_scope, str) else PureWindowsPath(".")
    if (not isinstance(raw_scope, str) or not raw_scope or "\\" in raw_scope or ":" in raw_scope
            or scope.is_absolute() or windows_scope.is_absolute() or windows_scope.drive
            or any(part in {"", ".", ".."} for part in scope.parts)
            or transaction.get("target_scope") != scope.as_posix()
            or transaction.get("test_only") is not report.get("test_only")
            or report.get("job_id") != typed["manifest"].get("job_id")
            or report.get("stage_id") != request.get("stage_id")
            or report.get("review_vault_root") != transaction.get("review_vault_root")
            or report.get("target_scope") != transaction.get("target_scope")
            or report.get("bundle_stage_manifest_path") != transaction.get("bundle_stage_manifest_path")
            or report.get("transaction_id") != transaction.get("transaction_id")
            or resolve_local_path(report.get("transaction_stage_manifest_path", ""), require_exists=True)
            != transaction_stage_path):
        raise WorkflowFailure("review_vault_rollback_identity_mismatch")

    review_root = resolve_local_path(transaction["review_vault_root"], require_exists=True)
    transaction_files = transaction["files"]
    report_files = report["files"]
    transaction_by_path = {item["path"]: item for item in transaction_files}
    report_by_path = {item["path"]: item for item in report_files}
    if (len(transaction_by_path) != len(transaction_files)
            or len(report_by_path) != len(report_files)
            or set(report_by_path) != set(transaction_by_path)):
        raise WorkflowFailure("review_vault_rollback_file_set_mismatch")
    for relative_path, item in transaction_by_path.items():
        relative = PurePosixPath(relative_path)
        windows_relative = PureWindowsPath(relative_path)
        if (not relative.parts or relative.is_absolute() or windows_relative.is_absolute()
                or windows_relative.drive or "\\" in relative_path or ":" in relative_path
                or any(part in {"", ".", ".."} for part in relative.parts)
                or not relative.is_relative_to(scope)):
            raise WorkflowFailure("unsafe_review_vault_transaction_path")
        target = resolve_local_path(str(review_root.joinpath(*relative.parts)))
        if not is_within(target, review_root):
            raise WorkflowFailure("path_outside_review_root")
        outcome = report_by_path[relative_path]
        if any(outcome[field] != item[field] for field in ("path", "source_path", "sha256", "before_sha256")):
            raise WorkflowFailure("review_vault_rollback_file_identity_mismatch")
        if item["action"] == "created":
            if outcome["action"] != "removed" or target.exists():
                raise WorkflowFailure("review_vault_rollback_created_file_remains")
        elif item["action"] == "same":
            if (outcome["action"] != "preserved_external" or not target.is_file()
                    or hash_file(target) != item["sha256"]):
                raise WorkflowFailure("review_vault_rollback_preserved_file_changed")
        else:
            raise WorkflowFailure("review_vault_rollback_transaction_action_invalid")


def _self_hash(value: dict[str, Any]) -> str:
    return _sha(canonical_json({key: item for key, item in value.items() if key != "manifest_sha256"}))


def _schema(value: dict[str, Any], name: str) -> None:
    path = Path(__file__).resolve().parents[1] / "schemas" / f"{name}.schema.json"
    try:
        import jsonschema
        jsonschema.Draft202012Validator(load_json(path), format_checker=jsonschema.FormatChecker()).validate(value)
    except ImportError as error:
        raise WorkflowFailure("schema_validator_unavailable") from error
    except Exception as error:
        if error.__class__.__module__.startswith("jsonschema"):
            raise WorkflowFailure("invalid_request_schema", name) from error
        raise


def _safe_component(value: str, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", value) or value.endswith((".", " ")):
        raise WorkflowFailure("invalid_path_component", field)
    if value.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        raise WorkflowFailure("invalid_path_component", field)
    return value


def _job_scope(request: dict[str, Any]) -> tuple[Path, Path, dict[str, Any]]:
    policy_path = resolve_local_path(request["policy_path"], require_exists=True)
    job_root = resolve_local_path(request["job_root"], require_exists=True)
    if not policy_path.is_file() or not job_root.is_dir():
        raise WorkflowFailure("invalid_job_scope")
    policy = load_json(policy_path)
    roots = validate_policy(policy)
    if job_root not in roots["job_roots"]:
        raise WorkflowFailure("job_root_not_allowed")
    if any(_overlap(job_root, protected) for protected in roots["production_roots"] + roots["review_vault_roots"]):
        raise WorkflowFailure("unsafe_job_root")
    return job_root, policy_path, {"policy": policy, "roots": roots, "policy_sha256": hash_file(policy_path)}


def _overlap(left: Path, right: Path) -> bool:
    return is_within(left, right) or is_within(right, left)


def _run_dir(job_root: Path, run_id: str) -> Path:
    root = job_root / "workflow-runs"
    target = root / _safe_component(run_id, "run_id")
    if any(is_link_or_reparse(path) for path in (root, target)):
        raise WorkflowFailure("unsafe_run_path")
    if root.exists() and not root.is_dir():
        raise WorkflowFailure("unsafe_run_path")
    if not is_within(target, job_root):
        raise WorkflowFailure("unsafe_run_path")
    return target


def _dag(request: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = request["nodes"]
    by_id: dict[str, dict[str, Any]] = {}
    for node in nodes:
        node_id = _safe_component(node["node_id"], "node_id")
        if node_id in by_id:
            raise WorkflowFailure("duplicate_node_id")
        if node["command_kind"] not in ADAPTERS and node["command_kind"] not in UNAVAILABLE:
            raise WorkflowFailure("unknown_command_kind")
        by_id[node_id] = node
    indegree = {node_id: 0 for node_id in by_id}
    downstream: dict[str, list[str]] = {node_id: [] for node_id in by_id}
    for node_id, node in by_id.items():
        for dependency in node["depends_on"]:
            if dependency not in by_id or dependency == node_id:
                raise WorkflowFailure("unknown_dependency")
            indegree[node_id] += 1
            downstream[dependency].append(node_id)
        for reference in node["input_refs"]:
            if reference["node_id"] not in by_id or reference["node_id"] not in node["depends_on"]:
                raise WorkflowFailure("invalid_input_reference")
    order = [node["node_id"] for node in nodes if indegree[node["node_id"]] == 0]
    sorted_ids: list[str] = []
    while order:
        current = order.pop(0)
        sorted_ids.append(current)
        for child in downstream[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                order.append(child)
    if len(sorted_ids) != len(nodes):
        raise WorkflowFailure("cyclic_workflow")
    return [by_id[node_id] for node_id in sorted_ids]


def _registration_path_for(node: dict[str, Any], request: dict[str, Any], root_manifest: Path | None) -> Path:
    if node["command_kind"] == "register_pdf":
        job_req = node["request"]
        return Path(job_req["job_root"]) / job_req["job_id"] / "manifest.json"
    if root_manifest is not None:
        return root_manifest
    for ancestor in request["nodes"]:
        if ancestor["command_kind"] == "register_pdf":
            job_req = ancestor["request"]
            return Path(job_req["job_root"]) / job_req["job_id"] / "manifest.json"
    raise WorkflowFailure("registration_required")


def _output_paths(node: dict[str, Any], manifest_path: Path) -> dict[str, Path]:
    kind = node["command_kind"]
    if kind == "register_pdf":
        job_req = node["request"]
        job = Path(job_req["job_root"]) / job_req["job_id"]
        return {name: job / name for name in ("manifest.json", "capabilities.json", "preflight-report.json")}
    if kind in SOURCE_STAGE_TYPES:
        stage_id = node["request"].get("stage_id")
        if not isinstance(stage_id, str):
            return {}
        stage_dir = manifest_path.parent / "source-stages" / _safe_component(stage_id, "stage_id")
        return {"stage-manifest.json": stage_dir / "stage-manifest.json"}
    if kind == "quality_record":
        event_id = _safe_component(node["request"].get("event_id", ""), "event_id")
        event_dir = manifest_path.parent / "control-events" / event_id
        return {"event.json": event_dir / "event.json", "manifest.json": event_dir / "manifest.json"}
    if kind == "quality_resume":
        event_id = _safe_component(node["request"].get("stage_id", ""), "stage_id")
        event_dir = manifest_path.parent / "control-events" / event_id
        return {"event.json": event_dir / "event.json", "manifest.json": event_dir / "manifest.json"}
    if kind == "activity_report":
        target = resolve_local_path(node["request"]["output_path"])
        if not is_within(target, manifest_path.parent.parent):
            raise WorkflowFailure("unsafe_activity_report_target")
        return {"activity-report.json": target}
    if kind not in ADAPTERS:
        return {}
    stage_id = node["request"].get("stage_id")
    if not isinstance(stage_id, str):
        return {}
    stage_dir = manifest_path.parent / "workflow-stages" / _safe_component(stage_id, "stage_id")
    paths = {"stage-manifest.json": stage_dir / "stage-manifest.json"}
    registry_path = Path(__file__).resolve().parents[1] / "schemas" / "workflow_stage_registry.json"
    stage_type = STAGE_TYPES.get(ADAPTERS[kind][3])
    if stage_type:
        try:
            registry = load_json(registry_path)["workflow_stages"]
            for output in registry.get(stage_type, []):
                paths[output] = stage_dir / output
        except (KeyError, TypeError):
            pass
    return paths


def _reference_path(node: dict[str, Any], output_name: str, manifest_path: Path) -> Path:
    paths = _output_paths(node, manifest_path)
    path = paths.get(output_name)
    if path is None:
        raise WorkflowFailure("unknown_output_reference")
    return path


def _bind_request(node: dict[str, Any], outputs: dict[str, dict[str, str]], request_nodes: dict[str, dict[str, Any]],
                  manifest_path: Path | None, *, attempt: int = 1) -> dict[str, Any]:
    value = copy.deepcopy(node["request"])
    for reference in node["input_refs"]:
        source_id = reference["node_id"]
        source_node = request_nodes[source_id]
        source_paths = outputs.get(source_id)
        if source_paths and reference["output_name"] in source_paths:
            resolved = source_paths[reference["output_name"]]
        else:
            source_manifest = _registration_path_for(source_node, {"nodes": list(request_nodes.values())}, manifest_path)
            resolved = str(_reference_path(source_node, reference["output_name"], Path(source_manifest)))
        pointer = reference["target_field"].lstrip("/").split("/")
        if len(pointer) == 1:
            field = pointer[0].replace("~1", "/").replace("~0", "~")
            current = value.get(field)
            if isinstance(current, list):
                if resolved not in current:
                    current.append(resolved)
            else:
                value[field] = resolved
        elif len(pointer) == 2 and pointer[1].isdigit():
            field = pointer[0].replace("~1", "/").replace("~0", "~")
            current = value.get(field)
            if not isinstance(current, list):
                raise WorkflowFailure("invalid_input_reference")
            index = int(pointer[1])
            if index >= len(current):
                raise WorkflowFailure("invalid_input_reference")
            current[index] = resolved
        else:
            raise WorkflowFailure("invalid_input_reference")
    if manifest_path is not None and "manifest_path" in value and node["command_kind"] != "register_pdf":
        explicitly_referenced = any(reference["target_field"] == "/manifest_path" for reference in node["input_refs"])
        if not explicitly_referenced:
            supplied = resolve_local_path(value["manifest_path"])
            if supplied != manifest_path:
                raise WorkflowFailure("manifest_path_mismatch")
        value["manifest_path"] = str(manifest_path)
    if attempt > 1 and node["command_kind"] != "quality_resume" and isinstance(value.get("stage_id"), str):
        base = value["stage_id"][: max(1, 72 - len(str(attempt)))]
        value["stage_id"] = f"{base}-r{attempt}"
    return value


def _validate_plan_inputs(request: dict[str, Any], order: list[dict[str, Any]], job_root: Path,
                          root_manifest: Path | None) -> tuple[Path, list[dict[str, Any]]]:
    node_map = {node["node_id"]: node for node in order}
    registration_nodes = [node for node in order if node["command_kind"] == "register_pdf"]
    if root_manifest is None and len(registration_nodes) != 1:
        raise WorkflowFailure("registration_required")
    if root_manifest is not None:
        registration = validate_job_manifest(root_manifest)
        if Path(registration["manifest"]["job_dir"]).parent != job_root:
            raise WorkflowFailure("job_root_mismatch")
    manifest_path = root_manifest or _registration_path_for(registration_nodes[0], request, None)
    if Path(manifest_path).parent.parent != job_root:
        raise WorkflowFailure("job_root_mismatch")
    predicted: dict[str, dict[str, str]] = {}
    for node in order:
        kind = node["command_kind"]
        if kind in UNAVAILABLE:
            continue
        adapter = ADAPTERS[kind]
        node_request = _bind_request(node, predicted, node_map, manifest_path)
        if kind == "register_pdf":
            if node_request.get("job_root") != str(job_root) or Path(node_request.get("policy_path", "")) != Path(request["policy_path"]):
                raise WorkflowFailure("registration_scope_mismatch")
        else:
            if kind == "quality_resume":
                if node.get("input_refs"):
                    raise WorkflowFailure("quality_resume_input_refs_forbidden")
                _validate_quality_resume_template(node_request)
                predicted[node["node_id"]] = {name: str(path) for name, path in _output_paths(
                    {**node, "request": node_request}, manifest_path).items()}
                continue
            if kind == "activity_report":
                report = _bind_request(node, predicted, node_map, manifest_path)
                _schema(report, adapter[2])
                run_descriptors = [*report["baseline_runs"], *report["candidate_runs"]]
                for descriptor in run_descriptors:
                    candidate_manifest = resolve_local_path(descriptor["manifest_path"], require_exists=True)
                    registered = validate_job_manifest(candidate_manifest)
                    if Path(registered["manifest"]["job_dir"]).parent != job_root:
                        raise WorkflowFailure("job_root_mismatch")
                target = resolve_local_path(report["output_path"])
                if not is_within(target, job_root):
                    raise WorkflowFailure("unsafe_activity_report_target")
                predicted[node["node_id"]] = {"activity-report.json": str(target)}
                continue
            if kind == "workflow_cache_inspect":
                _validate_cache_inspect_request(node_request, manifest_path)
                predicted[node["node_id"]] = {}
                continue
            if node_request.get("manifest_path") != str(manifest_path):
                raise WorkflowFailure("registration_reference_required")
        _schema(node_request, adapter[2])
        outputs = _output_paths({**node, "request": node_request}, manifest_path)
        predicted[node["node_id"]] = {name: str(path) for name, path in outputs.items()}
    return Path(manifest_path), order


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_link_or_reparse(path.parent) or is_link_or_reparse(path):
        raise WorkflowFailure("unsafe_run_path")
    temp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except FileExistsError as error:
        raise WorkflowFailure("run_write_conflict") from error
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _new_run_record(request: dict[str, Any], plan_hash: str, request_hash: str) -> dict[str, Any]:
    record = {"schema_version": "1.0", "run_id": request["run_id"], "plan_sha256": plan_hash,
        "request_sha256": request_hash, "cache_mode": request["cache_mode"], "status": "pending", "nodes": [
            {"node_id": node["node_id"], "command_kind": node["command_kind"], "status": "pending", "attempt": 0,
             "request_sha256": _sha(canonical_json(node["request"])), "request_path": None,
             "output_paths": {}, "output_sha256": {}, "external_inputs": {},
             "exit_code": None, "code": None, "cache_status": "not_cacheable", "cache_key": None,
             "cache_request_path": None, "reused_from": None, "original_elapsed_ms": None,
             "lookup_elapsed_ms": 0, "adapter_elapsed_ms": 0}
            for node in request["nodes"]]}
    record["manifest_sha256"] = _self_hash(record)
    return record


def _save_run(path: Path, record: dict[str, Any]) -> None:
    record["manifest_sha256"] = _self_hash(record)
    _schema(record, "workflow_run_manifest")
    _atomic_write(path, canonical_json(record))


def _load_run(run_dir: Path, request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    plan_path = run_dir / "plan.json"
    manifest_path = run_dir / "run-manifest.json"
    if not plan_path.is_file() or not manifest_path.is_file() or is_link_or_reparse(plan_path) or is_link_or_reparse(manifest_path):
        raise WorkflowFailure("run_incomplete")
    plan_bytes = plan_path.read_bytes()
    plan = load_json(plan_path)
    record = load_json(manifest_path)
    if plan != request or _sha(plan_bytes) != record.get("plan_sha256") or record.get("request_sha256") != _sha(canonical_json(request)):
        raise WorkflowFailure("run_request_mismatch")
    if record.get("manifest_sha256") != _self_hash(record):
        raise WorkflowFailure("run_manifest_corrupt")
    _schema(record, "workflow_run_manifest")
    return plan, record


def _plan(request_path: Path) -> int:
    request = load_workflow_request(request_path, "workflow_request")
    root, _, policy_info = _job_scope(request)
    _safe_component(request["run_id"], "run_id")
    order = _dag(request)
    root_manifest = resolve_local_path(request["manifest_path"], require_exists=True) if request.get("manifest_path") else None
    manifest_path, order = _validate_plan_inputs(request, order, root, root_manifest)
    # Every bootstrap source remains outside every configured output or protected scope.
    for node in order:
        if node["command_kind"] == "register_pdf":
            source = resolve_local_path(node["request"]["source_pdf"], require_exists=True)
            if not source.is_file() or source.suffix.lower() != ".pdf":
                raise WorkflowFailure("invalid_source_pdf")
            if any(_overlap(source.parent, configured) for scope in ("job_roots", "production_roots", "review_vault_roots")
                   for configured in policy_info["roots"][scope]):
                raise WorkflowFailure("source_scope_overlap")
    run_dir = _run_dir(root, request["run_id"])
    request_hash = _sha(canonical_json(request))
    if run_dir.exists():
        _, old = _load_run(run_dir, request)
        return _response("complete", "plan_idempotent", request, old, run_dir)
    run_dir.mkdir(parents=True)
    plan_bytes = canonical_json(request)
    _atomic_write(run_dir / "plan.json", plan_bytes)
    record = _new_run_record(request, _sha(plan_bytes), request_hash)
    _save_run(run_dir / "run-manifest.json", record)
    return _response("complete", "planned", request, record, run_dir)


def _node_output_hashes(node: dict[str, Any], node_record: dict[str, Any], manifest_path: Path) -> dict[str, str]:
    kind = node["command_kind"]
    adapter = ADAPTERS.get(kind)
    if adapter is None:
        return {}
    family = adapter[3]
    if family == "registration":
        typed = validate_job_manifest(manifest_path)
        return {name: hash_file(path) for name, path in {
            "manifest.json": manifest_path,
            "capabilities.json": manifest_path.parent / "capabilities.json",
            "preflight-report.json": manifest_path.parent / "preflight-report.json",
        }.items()}
    request = node.get("request", {})
    if family == "workflow_cache_inspect":
        response_path = _cache_inspect_response_path(node_record)
        cache_snapshot = _replay_cache_inspect(node_record, manifest_path)
        if response_path.read_bytes() != cache_snapshot:
            raise WorkflowFailure("completed_output_changed")
        return {"response.json": hash_file(response_path)}
    if family == "quality_resume":
        template = node.get("request", {})
        paths = _validate_quality_resume_completed(request, node_record, template, manifest_path)
        return {name: hash_file(path) for name, path in paths.items()}
    if family == "review_impact_compare":
        from review_impact import load_review_impact_stage
        stage_manifest = manifest_path.parent / "workflow-stages" / _safe_component(
            request["stage_id"], "stage_id") / "stage-manifest.json"
        typed = load_review_impact_stage(
            stage_manifest, allow_controlled_test=bool(request.get("allow_controlled_test", False)))
        registration = validate_job_manifest(manifest_path)["manifest"]
        stage = typed["stage"]
        if (stage["manifest"].get("request_sha256") != _sha(canonical_json(request))
                or stage["manifest"].get("job_id") != registration["job_id"]
                or Path(stage["job"]["manifest_path"]).resolve() != manifest_path.resolve()):
            raise WorkflowFailure("review_impact_workflow_binding_mismatch")
        paths = dict(typed["stage"]["output_paths"])
        paths["stage-manifest.json"] = stage_manifest
        return {name: hash_file(path) for name, path in paths.items()}
    if family == "quality_recheck":
        typed, report = _validate_quality_recheck_stage(request, node_record, manifest_path)
        expected_state = "waiting_model" if report["status"] == "waiting_model" else "waiting_human"
        valid_states = {expected_state}
        if expected_state == "waiting_model":
            valid_states.add("complete")
        elif _matching_quality_resolution(request, typed, report, manifest_path) is not None:
            valid_states.add("complete")
        if (node_record.get("status") not in valid_states
                or (node_record.get("status") == "complete"
                    and node_record.get("code") not in {"model_result_imported", "quality_resolution_matched"})):
            raise WorkflowFailure("quality_recheck_wait_state_mismatch")
        paths = dict(typed["output_paths"])
        stage_manifest = manifest_path.parent / "workflow-stages" / request["stage_id"] / "stage-manifest.json"
        paths["stage-manifest.json"] = stage_manifest
        return {name: hash_file(path) for name, path in paths.items()}
    if family == "quality_status":
        from quality_control import resolve_quality_control
        result = resolve_quality_control(manifest_path, stage_kind=request["stage_kind"], purpose="integrity_only")
        snapshot = {"status": "complete", "code": "status", "paused": result["paused"],
                    "stage_kind": result["stage_kind"], "quality_epoch": result["quality_epoch"],
                    "events": result["events"], "pause_event_ids": [event["event_id"] for event in result["pause_events"]]}
        response_path = Path(node_record["request_path"]).parent / "response.json"
        response = load_json(response_path) if response_path.is_file() else {}
        if not response_path.is_file() or any(response.get(key) != value for key, value in snapshot.items()):
            raise WorkflowFailure("completed_output_changed")
        return {"response.json": hash_file(response_path)}
    if family == "quality_record":
        from quality_control import resolve_quality_control
        resolve_quality_control(manifest_path, stage_kind=request["stage_kind"], purpose="integrity_only")
        paths = _output_paths(node, manifest_path)
        return {name: hash_file(path) for name, path in paths.items() if path.is_file()}
    if family == "activity_record":
        _replay_fixed_request(kind, node_record)
        response_path = Path(node_record["request_path"]).parent / "response.json"
        return {"response.json": hash_file(response_path)}
    if family == "activity_report":
        _replay_fixed_request(kind, node_record)
        path = _output_paths({**node, "request": request}, manifest_path)["activity-report.json"]
        return {"activity-report.json": hash_file(path)}
    if family in {"package_review_submit", "package_review_status"}:
        actual_paths = _package_review_completed_paths(
            kind, request, node_record, manifest_path)
        return {name: hash_file(path) for name, path in actual_paths.items()}
    stage_id = request.get("stage_id")
    if not isinstance(stage_id, str):
        return {}
    if family in SOURCE_STAGE_TYPES:
        stage_manifest = manifest_path.parent / "source-stages" / stage_id / "stage-manifest.json"
        from source_contract import validate_stage
        stage = validate_stage(stage_manifest, expected_stage_type=SOURCE_STAGE_TYPES[family])
        if family == "source_review":
            from source_review import load_review_stage
            load_review_stage(stage_manifest)
        elif family == "source_advance":
            _validate_source_advance_public(node_record, manifest_path, stage_manifest)
        return {name: hash_file(path) for name, path in stage["output_paths"].items()} | {"stage-manifest.json": hash_file(stage_manifest)}
    stage_manifest = manifest_path.parent / "workflow-stages" / stage_id / "stage-manifest.json"
    stage_type = STAGE_TYPES.get(family)
    if stage_type:
        allow_controlled = bool(request.get("allow_controlled_test", False))
        typed = validate_workflow_stage(stage_manifest, expected_stage_type=stage_type, allow_controlled_test=allow_controlled)
        if family == "review_vault_plan":
            # Keep the original create/same actions as immutable planning-time evidence.
            _validate_review_vault_plan_snapshot(request, node_record, manifest_path, typed)
        elif family == "review_vault_apply":
            import review_vault
            try:
                review_vault.load_review_vault_transaction(
                    stage_manifest, allow_controlled_test=allow_controlled)
            except review_vault.ReviewVaultError as error:
                raise WorkflowFailure(error.code, str(error)) from error
        elif family == "review_vault_verify":
            import review_vault
            try:
                review_vault.load_review_vault_verify_stage(
                    stage_manifest, allow_controlled_test=allow_controlled)
            except review_vault.ReviewVaultError as error:
                raise WorkflowFailure(error.code, str(error)) from error
        elif family == "review_vault_rollback":
            _validate_review_vault_rollback_snapshot(request, node_record, manifest_path, typed)
        elif family == "task_import":
            from workflow_task import load_translation_stage
            load_translation_stage(stage_manifest, allow_controlled_test=allow_controlled)
        elif family == "requirements_import":
            from requirements_draft import load_requirements_stage
            load_requirements_stage(stage_manifest, allow_controlled_test=allow_controlled)
        elif family == "articles":
            from draft_articles import load_articles_stage
            load_articles_stage(stage_manifest, allow_controlled_test=allow_controlled)
        elif family == "semantic_import":
            from semantic_review import load_semantic_stage
            load_semantic_stage(stage_manifest, allow_controlled_test=allow_controlled)
        elif family == "sampling":
            from sampling import load_sampling_stage
            load_sampling_stage(stage_manifest, allow_controlled_test=allow_controlled)
        elif family == "reference":
            from reference_check import load_reference_stage
            load_reference_stage(stage_manifest, allow_controlled_test=allow_controlled)
        elif family == "audit_bundle":
            from audit_bundle import load_bundle_stage
            load_bundle_stage(stage_manifest, allow_controlled_test=allow_controlled)
        elif family.startswith("goldset_"):
            from goldset import load_goldset_stage
            load_goldset_stage(stage_manifest, allow_controlled_test=allow_controlled)
        if family in {"task_export", "requirements_export", "semantic_export", "historical",
                      "goldset_export", "goldset_freeze", "goldset_evaluate"}:
            _replay_fixed_request(kind, node_record)
        return {name: hash_file(path) for name, path in typed["output_paths"].items()} | {"stage-manifest.json": hash_file(stage_manifest)}
    return {}


def _validate_cache_inspect_request(request: dict[str, Any], manifest_path: Path) -> None:
    """Require a complete nested workflow request scoped to this registered job and policy."""
    _schema(request, "workflow_request")
    if not isinstance(request.get("manifest_path"), str):
        raise WorkflowFailure("cache_inspect_manifest_required")
    nested_manifest = resolve_local_path(request["manifest_path"], require_exists=True)
    if nested_manifest != manifest_path:
        raise WorkflowFailure("cache_inspect_manifest_mismatch")
    nested_root, nested_policy, _ = _job_scope(request)
    registration = validate_job_manifest(manifest_path)["manifest"]
    registered_policy = resolve_local_path(registration["policy_path"], require_exists=True)
    if (nested_root != manifest_path.parent.parent or nested_policy != registered_policy):
        raise WorkflowFailure("cache_inspect_job_scope_mismatch")
    _dag(request)


def _validate_quality_resume_template(request: dict[str, Any]) -> dict[str, Any]:
    """Validate the workflow-only deferred-events wrapper through the component schema."""
    materialized = copy.deepcopy(request)
    if "reviewer_events_path" in materialized:
        if "reviewer_events" in materialized:
            raise WorkflowFailure("reviewer_events_path_inline_conflict")
        raw_path = materialized.pop("reviewer_events_path")
        if not isinstance(raw_path, str) or not raw_path:
            raise WorkflowFailure("reviewer_events_path_invalid")
        event_path = resolve_local_path(raw_path)
        if is_link_or_reparse(event_path) or (event_path.exists() and not event_path.is_file()):
            raise WorkflowFailure("reviewer_events_path_invalid")
        materialized["reviewer_events"] = []
    _schema(materialized, "quality_control_resume_request")
    return materialized


def _materialize_quality_resume_request(template: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    materialized = _validate_quality_resume_template(template)
    if "reviewer_events_path" not in template:
        return materialized, {}
    event_path = resolve_local_path(template["reviewer_events_path"])
    if not event_path.exists():
        return None, {}
    if is_link_or_reparse(event_path) or not event_path.is_file():
        raise WorkflowFailure("reviewer_events_path_invalid")
    try:
        event_bytes = event_path.read_bytes()
        from json_io import loads as strict_json_loads
        events = strict_json_loads(event_bytes.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise WorkflowFailure("reviewer_events_file_invalid") from error
    if not isinstance(events, list):
        raise WorkflowFailure("reviewer_events_file_invalid")
    materialized["reviewer_events"] = events
    _schema(materialized, "quality_control_resume_request")
    return materialized, {"reviewer_events": {"path": str(event_path), "sha256": _sha(event_bytes)}}


def _quality_recheck_report_and_typed(request: dict[str, Any], manifest_path: Path) -> tuple[dict[str, Any], dict[str, Any], Path]:
    stage_manifest = resolve_local_path(request["recheck_stage_manifest_path"], require_exists=True)
    job_stage_root = (manifest_path.parent / "workflow-stages").resolve()
    if (stage_manifest.name != "stage-manifest.json"
            or stage_manifest.parent.parent != job_stage_root):
        raise WorkflowFailure("resume_recheck_stage_path_invalid")
    typed = validate_workflow_stage(stage_manifest, expected_stage_type="quality_recheck",
        allow_controlled_test=request["allow_controlled_test"])
    stage_record = typed["manifest"]
    report_path = typed["output_paths"].get("recheck-report.json")
    review_path = typed["output_paths"].get("required-human-review.json")
    if report_path is None or review_path is None:
        raise WorkflowFailure("resume_recheck_outputs_missing")
    report = load_json(report_path)
    review = load_json(review_path)
    validate_workflow_document(report, "quality_control_recheck_report")
    validate_workflow_document(review, "quality_control_required_human_review")
    request_role = next((item for item in stage_record["inputs"] if item.get("role") == "recheck_request"), None)
    if request_role is None:
        raise WorkflowFailure("resume_recheck_request_missing")
    request_path = resolve_local_path(request_role["path"], require_exists=True)
    source_request = load_workflow_request(request_path, "quality_control_recheck_request")
    source_payload = {key: value for key, value in source_request.items() if key != "manifest_path"}
    if (stage_record.get("stage_id") != source_request.get("stage_id")
            or stage_manifest.parent.name != source_request.get("stage_id")
            or stage_record.get("request_sha256") != _sha(canonical_json(source_payload))
            or stage_record.get("job_id") != validate_job_manifest(manifest_path)["manifest"]["job_id"]
            or report.get("status") != "awaiting_human_review"):
        raise WorkflowFailure("resume_recheck_stage_mismatch")
    return typed, report, request_path


def _quality_history_model_pair(source_request: dict[str, Any], typed: dict[str, Any],
                                manifest_path: Path) -> None:
    export_path = source_request.get("model_task_stage_manifest_path")
    if export_path is None:
        return
    resolved_export = resolve_local_path(export_path, require_exists=True)
    expected_export = (manifest_path.parent / "workflow-stages" /
                       _safe_component(Path(export_path).parent.name, "model_task_stage_id") / "stage-manifest.json").resolve()
    if resolved_export != expected_export:
        raise WorkflowFailure("resume_model_export_path_invalid")
    export_stage = validate_workflow_stage(resolved_export, expected_stage_type="quality_recheck",
        allow_controlled_test=source_request["allow_controlled_test"])
    task_path = export_stage["output_paths"].get("recheck-model-task.json")
    request_role = next((item for item in export_stage["manifest"]["inputs"]
                         if item.get("role") == "recheck_request"), None)
    if task_path is None or request_role is None:
        raise WorkflowFailure("resume_model_export_missing")
    export_request_path = resolve_local_path(request_role["path"], require_exists=True)
    export_request = load_workflow_request(export_request_path, "quality_control_recheck_request")
    export_payload = {key: value for key, value in export_request.items() if key != "manifest_path"}
    task = load_json(task_path)
    export_report = load_json(export_stage["output_paths"]["recheck-report.json"])
    if (export_stage["manifest"].get("request_sha256") != _sha(canonical_json(export_payload))
            or export_request.get("model_task_id") != task.get("task_id")
            or export_request.get("expected_model_producer") != task.get("expected_producer")
            or export_report.get("status") != "waiting_model"
            or export_stage["manifest"].get("job_id") != typed["manifest"].get("job_id")):
        raise WorkflowFailure("resume_model_export_mismatch")
    bound_inputs = {item["role"]: resolve_local_path(item["path"], require_exists=True)
                    for item in typed["manifest"]["inputs"]}
    if (bound_inputs.get("prior_model_task_stage_manifest") != resolved_export
            or bound_inputs.get("prior_model_task") != task_path.resolve()
            or "model_result" not in bound_inputs):
        raise WorkflowFailure("resume_model_import_binding_mismatch")


def _validate_quality_resume_completed(request: dict[str, Any], node_record: dict[str, Any],
                                       template: dict[str, Any], manifest_path: Path) -> dict[str, Path]:
    request_path = resolve_local_path(str(node_record.get("request_path", "")), require_exists=True)
    materialized = load_workflow_request(request_path, "quality_control_resume_request")
    if _sha(canonical_json(materialized)) != node_record.get("request_sha256"):
        raise WorkflowFailure("completed_request_changed")
    expected_template = copy.deepcopy(template)
    if "reviewer_events_path" in expected_template:
        event_path = resolve_local_path(expected_template.pop("reviewer_events_path"), require_exists=True)
        if is_link_or_reparse(event_path) or not event_path.is_file():
            raise WorkflowFailure("reviewer_events_path_invalid")
        try:
            event_bytes = event_path.read_bytes()
            from json_io import loads as strict_json_loads
            events = strict_json_loads(event_bytes.decode("utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise WorkflowFailure("reviewer_events_file_invalid") from error
        binding = {"reviewer_events": {"path": str(event_path), "sha256": _sha(event_bytes)}}
        if node_record.get("external_inputs") != binding:
            raise WorkflowFailure("external_input_changed")
        if not isinstance(events, list):
            raise WorkflowFailure("reviewer_events_file_invalid")
        expected_template["reviewer_events"] = events
    elif node_record.get("external_inputs") not in ({}, None):
        raise WorkflowFailure("unexpected_external_input")
    _schema(expected_template, "quality_control_resume_request")
    if materialized != expected_template or materialized["manifest_path"] != str(manifest_path):
        raise WorkflowFailure("quality_resume_request_binding_mismatch")

    typed, report, source_request_path = _quality_recheck_report_and_typed(materialized, manifest_path)
    source_request = load_workflow_request(source_request_path, "quality_control_recheck_request")
    source_record = typed["manifest"]
    if (source_request.get("stage_kind") != materialized["stage_kind"]
            or report.get("stage_kind") != materialized["stage_kind"]
            or report.get("pause_event_refs") != materialized["pause_event_refs"]
            or any(report.get("accepted_revision", {}).get(key) != value
                   for key, value in materialized["accepted_revision"].items())):
        raise WorkflowFailure("quality_resume_recheck_binding_mismatch")
    _quality_history_model_pair(source_request, typed, manifest_path)

    from quality_control import resolve_quality_control
    current = resolve_quality_control(manifest_path, stage_kind=materialized["stage_kind"], purpose="integrity_only")
    if current["paused"]:
        raise WorkflowFailure("quality_resume_not_current")
    matches = [event for event in current["events"]
               if event.get("event_kind") == "resolution" and event.get("event_id") == materialized["stage_id"]]
    if len(matches) != 1:
        raise WorkflowFailure("quality_resolution_event_missing")
    event = matches[0]
    recheck_path = resolve_local_path(materialized["recheck_stage_manifest_path"], require_exists=True)
    if (event.get("_stale_resolution", False) or event.get("request_sha256") != _sha(canonical_json(materialized))
            or event.get("stage_kind") != materialized["stage_kind"]
            or event.get("recheck_stage_manifest_path") != str(recheck_path)
            or event.get("recheck_stage_sha256") != hash_file(recheck_path)
            or event.get("resolved_pause_refs") != materialized["pause_event_refs"]
            or event.get("job_id") != validate_job_manifest(manifest_path)["manifest"]["job_id"]):
        raise WorkflowFailure("quality_resolution_binding_mismatch")
    accepted = event.get("accepted_revision")
    if not isinstance(accepted, dict) or any(accepted.get(key) != value for key, value in materialized["accepted_revision"].items()):
        raise WorkflowFailure("quality_resolution_revision_mismatch")

    # Revalidation goes through the fixed public CLI. Its idempotent response may
    # list only event.json; the workflow-owned output binding remains both files.
    script = Path(__file__).resolve().parent / "quality_control.py"
    replay = subprocess.run([sys.executable, "-X", "utf8", str(script), "resume", "--request", str(request_path)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False)
    try:
        response = json.loads(replay.stdout)
    except json.JSONDecodeError as error:
        raise WorkflowFailure("quality_resume_replay_invalid") from error
    paths = _output_paths({"command_kind": "quality_resume", "request": materialized}, manifest_path)
    expected_event = paths["event.json"]
    listed = response.get("output_files")
    if (replay.returncode != 0 or response.get("status") != "complete"
            or response.get("code") not in {"resumed", "idempotent_resume"}
            or not isinstance(listed, list) or not listed
            or any(resolve_local_path(value, require_exists=True) not in set(paths.values()) for value in listed)
            or resolve_local_path(listed[0], require_exists=True) != expected_event):
        raise WorkflowFailure("quality_resume_replay_mismatch")
    event_doc = load_json(expected_event)
    event_manifest = load_json(paths["manifest.json"])
    if (event_doc.get("event_sha256") != event.get("event_sha256")
            or event_manifest.get("event_id") != materialized["stage_id"]
            or event_manifest.get("event_sha256") != hash_file(expected_event)):
        raise WorkflowFailure("quality_resolution_output_mismatch")
    return paths


def _matching_quality_resolution(request: dict[str, Any], typed: dict[str, Any], report: dict[str, Any],
                                 manifest_path: Path) -> dict[str, Any] | None:
    from quality_control import resolve_quality_control

    current = resolve_quality_control(manifest_path, stage_kind=request["stage_kind"], purpose="integrity_only")
    if current["paused"]:
        return None
    stage_manifest = (manifest_path.parent / "workflow-stages" / request["stage_id"] / "stage-manifest.json").resolve()
    matches = []
    for event in current["events"]:
        if (event.get("event_kind") != "resolution" or event.get("stage_kind") != request["stage_kind"]
                or event.get("_stale_resolution", False)):
            continue
        if report.get("status") == "awaiting_human_review":
            if (event.get("recheck_stage_manifest_path") == str(stage_manifest)
                    and event.get("recheck_stage_sha256") == hash_file(stage_manifest)):
                matches.append(event)
            continue
        if report.get("status") != "waiting_model":
            continue
        try:
            target_typed, target_report, _ = _quality_recheck_report_and_typed({
                "recheck_stage_manifest_path": event["recheck_stage_manifest_path"],
                "stage_kind": request["stage_kind"],
                "allow_controlled_test": request["allow_controlled_test"],
            }, manifest_path)
            target_role = next(item for item in target_typed["manifest"]["inputs"]
                               if item.get("role") == "recheck_request")
            target_request = load_workflow_request(
                resolve_local_path(target_role["path"], require_exists=True), "quality_control_recheck_request")
            if (target_request.get("model_task_stage_manifest_path") == str(stage_manifest)
                    and target_report.get("pause_event_refs") == report.get("pause_event_refs")):
                _quality_history_model_pair(target_request, target_typed, manifest_path)
                matches.append(event)
        except (WorkflowFailure, WorkflowError, ContractError, OSError, ValueError, KeyError, TypeError):
            continue
    if len(matches) != 1:
        return None
    event = matches[0]
    refs = report.get("pause_event_refs")
    accepted = report.get("accepted_revision", {})
    if (not isinstance(event.get("accepted_revision"), dict)
            or any(accepted.get(key) != value for key, value in event["accepted_revision"].items())
            or event.get("resolved_pause_refs") != refs):
        return None
    if report.get("status") == "awaiting_human_review":
        _quality_history_model_pair(request, typed, manifest_path)
    return event


def _promote_quality_resolution(node: dict[str, Any], node_record: dict[str, Any],
                                manifest_path: Path) -> None:
    if node["command_kind"] != "quality_recheck" or node_record.get("status") != "waiting_human":
        return
    request_path = resolve_local_path(str(node_record.get("request_path", "")), require_exists=True)
    request = load_workflow_request(request_path, "quality_control_recheck_request")
    typed, report = _validate_quality_recheck_stage(request, node_record, manifest_path)
    if _matching_quality_resolution(request, typed, report, manifest_path) is not None:
        node_record.update(status="complete", code="quality_resolution_matched")


def _promote_quality_model_export(order: list[dict[str, Any]], node_records: dict[str, dict[str, Any]],
                                  manifest_path: Path) -> None:
    request_nodes = {node["node_id"]: node for node in order}
    for node in order:
        record = node_records[node["node_id"]]
        if node["command_kind"] != "quality_recheck" or record.get("status") != "waiting_model":
            continue
        request_path = resolve_local_path(str(record.get("request_path", "")), require_exists=True)
        request = load_workflow_request(request_path, "quality_control_recheck_request")
        typed, report = _validate_quality_recheck_stage(request, record, manifest_path)
        if report.get("status") != "waiting_model":
            continue
        for consumer in order:
            consumer_record = node_records[consumer["node_id"]]
            if (node["node_id"] not in consumer.get("depends_on", [])
                    or consumer["command_kind"] != "quality_recheck"
                    or consumer_record.get("status") != "complete"):
                continue
            refs = [reference for reference in consumer.get("input_refs", [])
                    if reference.get("target_field") == "/model_task_stage_manifest_path"]
            if (len(refs) != 1 or refs[0].get("node_id") != node["node_id"]
                    or refs[0].get("output_name") != "stage-manifest.json"):
                continue
            consumer_path = resolve_local_path(str(consumer_record.get("request_path", "")), require_exists=True)
            consumer_request = load_workflow_request(consumer_path, "quality_control_recheck_request")
            if consumer_request.get("model_task_stage_manifest_path") != record.get("output_paths", {}).get("stage-manifest.json"):
                continue
            consumer_typed, consumer_report = _validate_quality_recheck_stage(
                consumer_request, consumer_record, manifest_path)
            if (consumer_report.get("status") == "awaiting_human_review"
                    and _matching_quality_resolution(consumer_request, consumer_typed,
                                                     consumer_report, manifest_path) is not None):
                record.update(status="complete", code="model_result_imported")
                break


def _validate_quality_recheck_stage(request: dict[str, Any], node_record: dict[str, Any],
                                    manifest_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate a committed quality wait stage and its current pause bindings."""
    from quality_control import resolve_quality_control

    request_path = resolve_local_path(str(node_record.get("request_path", "")), require_exists=True)
    saved_request = load_workflow_request(request_path, "quality_control_recheck_request")
    if saved_request != request or _sha(canonical_json(saved_request)) != node_record.get("request_sha256"):
        raise WorkflowFailure("completed_request_changed")
    stage_manifest = manifest_path.parent / "workflow-stages" / _safe_component(request["stage_id"], "stage_id") / "stage-manifest.json"
    typed = validate_workflow_stage(stage_manifest, expected_stage_type="quality_recheck",
        allow_controlled_test=request["allow_controlled_test"])
    payload = {key: value for key, value in request.items() if key != "manifest_path"}
    stage_record = typed["manifest"]
    if (stage_record.get("job_id") != validate_job_manifest(manifest_path)["manifest"]["job_id"]
            or stage_record.get("stage_id") != request["stage_id"]
            or stage_record.get("request_sha256") != _sha(canonical_json(payload))):
        raise WorkflowFailure("quality_recheck_stage_binding_mismatch")
    inputs = {item["role"]: resolve_local_path(item["path"], require_exists=True)
              for item in stage_record["inputs"]}
    if inputs.get("recheck_request") != request_path:
        raise WorkflowFailure("quality_recheck_request_input_mismatch")

    outputs = typed["output_paths"]
    required = {"recheck-report.json", "required-human-review.json", "rules-manifest.json"}
    if not required.issubset(outputs) or set(outputs) - (required | {"recheck-model-task.json"}):
        raise WorkflowFailure("quality_recheck_outputs_mismatch")
    if request.get("model_task_id") and "recheck-model-task.json" not in outputs:
        raise WorkflowFailure("quality_recheck_model_task_missing")
    report = load_json(outputs["recheck-report.json"])
    review = load_json(outputs["required-human-review.json"])
    rules = load_json(outputs["rules-manifest.json"])
    from workflow_contract import validate_workflow_document
    validate_workflow_document(report, "quality_control_recheck_report")
    validate_workflow_document(review, "quality_control_required_human_review")
    validate_workflow_document(rules, "quality_control_rules_manifest")
    if report.get("stage_kind") != request.get("stage_kind"):
        raise WorkflowFailure("quality_recheck_stage_kind_mismatch")
    current = resolve_quality_control(manifest_path, stage_kind=request["stage_kind"], purpose="integrity_only")
    if report["status"] not in {"waiting_model", "awaiting_human_review"}:
        raise WorkflowFailure("quality_recheck_not_waiting")

    if current["paused"]:
        expected_refs = {event["event_id"]: event["event_sha256"] for event in current["pause_events"]}
        report_refs = report["pause_event_refs"]
        actual_refs = {item["event_id"]: item["event_sha256"] for item in report_refs}
        if len(actual_refs) != len(report_refs) or actual_refs != expected_refs:
            raise WorkflowFailure("quality_recheck_pause_scope_stale")
    elif _matching_quality_resolution(request, typed, report, manifest_path) is None:
        raise WorkflowFailure("quality_recheck_pause_scope_stale")
    else:
        # A current exact resolution is validated from the append-only history
        # by the public resolver; replaying the old live-pause request is stale.
        return typed, report

    # Re-run the fixed public component CLI against the immutable request. Its
    # deterministic stage commit proves report, rules, task, result, and inputs
    # still match what the workflow recorded; a wait code alone is insufficient.
    script = Path(__file__).resolve().parent / "quality_control.py"
    replay = subprocess.run([sys.executable, "-X", "utf8", str(script), "recheck", "--request", str(request_path)],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False)
    try:
        replay_response = json.loads(replay.stdout)
    except json.JSONDecodeError as error:
        raise WorkflowFailure("quality_recheck_replay_invalid") from error
    expected_code = "waiting_model" if report["status"] == "waiting_model" else "recheck_requires_review"
    expected_output_files = {str(path.resolve()) for path in outputs.values()}
    replay_files = replay_response.get("output_files")
    if (replay.returncode != 2 or replay_response.get("status") != "blocked"
            or replay_response.get("code") != expected_code
            or replay_response.get("stage_manifest") != str(stage_manifest)
            or not isinstance(replay_files, list)
            or {str(resolve_local_path(value, require_exists=True)) for value in replay_files} != expected_output_files):
        raise WorkflowFailure("quality_recheck_replay_mismatch")
    rechecked = validate_workflow_stage(stage_manifest, expected_stage_type="quality_recheck",
        allow_controlled_test=request["allow_controlled_test"])
    if (rechecked["manifest"].get("manifest_sha256") != stage_record.get("manifest_sha256")
            or {name: hash_file(path) for name, path in rechecked["output_paths"].items()}
                != {name: hash_file(path) for name, path in outputs.items()}):
        raise WorkflowFailure("quality_recheck_replay_changed_snapshot")
    return typed, report


def _cache_inspect_response_path(node_record: dict[str, Any]) -> Path:
    request_path = resolve_local_path(str(node_record.get("request_path", "")), require_exists=True)
    return request_path.parent / "response.json"


def _validate_cache_inspect_response(response: Any) -> bytes:
    if (not isinstance(response, dict) or set(response) != {"status", "code", "entries"}
            or response.get("status") != "complete" or response.get("code") != "cache_inspected"
            or not isinstance(response.get("entries"), list)
            or any(not isinstance(entry, dict) for entry in response["entries"])):
        raise WorkflowFailure("cache_inspection_response_invalid")
    return canonical_json(response)


def _replay_cache_inspect(node_record: dict[str, Any], manifest_path: Path) -> bytes:
    request_path = resolve_local_path(str(node_record.get("request_path", "")), require_exists=True)
    request = load_workflow_request(request_path, "workflow_request")
    _validate_cache_inspect_request(request, manifest_path)
    script = Path(__file__).resolve().parent / "workflow_cache.py"
    result = subprocess.run([sys.executable, "-X", "utf8", str(script), "inspect", "--request", str(request_path)],
                           cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", check=False)
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise WorkflowFailure("completed_output_changed", "Cache inspection no longer returns a valid response.") from error
    try:
        snapshot = _validate_cache_inspect_response(response)
    except WorkflowFailure as error:
        raise WorkflowFailure("completed_output_changed", str(error)) from error
    if result.returncode != 0:
        raise WorkflowFailure("completed_output_changed", "Cache inspection no longer completes successfully.")
    return snapshot


def _package_review_completed_paths(kind: str, request: dict[str, Any], node_record: dict[str, Any],
                                   manifest_path: Path, output_files: Any = None) -> dict[str, Path]:
    """Resolve and validate package-review outputs from their actual typed origin stage."""
    recorded_paths = node_record.get("output_paths")
    if output_files is not None:
        if (not isinstance(output_files, list) or len(output_files) != 3
                or any(not isinstance(value, str) for value in output_files)):
            raise WorkflowFailure("package_review_output_paths_invalid")
        resolved = [resolve_local_path(value, require_exists=True) for value in output_files]
        names = [path.name for path in resolved]
        if len(set(names)) != len(names) or set(names) != {
                "submission.json", "ledger.json", "stage-manifest.json"}:
            raise WorkflowFailure("package_review_output_paths_invalid")
        recorded_paths = dict(zip(names, resolved))
    if (not isinstance(recorded_paths, dict)
            or set(recorded_paths) != {"submission.json", "ledger.json", "stage-manifest.json"}
            or any(not isinstance(value, str | Path) for value in recorded_paths.values())):
        raise WorkflowFailure("package_review_output_paths_invalid")
    actual_paths = {name: resolve_local_path(str(value), require_exists=True)
                    for name, value in recorded_paths.items()}
    stage_manifest = actual_paths["stage-manifest.json"]
    job_root = manifest_path.parent.parent.resolve()
    stage_root = (manifest_path.parent / "workflow-stages").resolve()
    if (stage_manifest.name != "stage-manifest.json"
            or stage_manifest.parent.parent != stage_root
            or not is_within(stage_manifest, job_root)):
        raise WorkflowFailure("package_review_stage_outside_job")
    expected_names = {"stage-manifest.json", "submission.json", "ledger.json"}
    if any(path.parent != stage_manifest.parent for path in actual_paths.values()):
        raise WorkflowFailure("package_review_output_paths_invalid")

    from package_review import load_package_review_stage

    allow_controlled = bool(request.get("allow_controlled_test", False))
    try:
        typed = validate_workflow_stage(stage_manifest, expected_stage_type="package_review_submit",
                                        required_outputs={"submission.json", "ledger.json"},
                                        allow_controlled_test=allow_controlled)
        loaded = load_package_review_stage(stage_manifest, allow_controlled_test=allow_controlled)
    except WorkflowError as error:
        raise WorkflowFailure(error.code, str(error)) from error
    expected_paths = {name: path.resolve() for name, path in typed["output_paths"].items()}
    expected_paths["stage-manifest.json"] = stage_manifest
    if (not loaded["current"] or set(expected_paths) != expected_names or actual_paths != expected_paths
            or loaded["stage"]["job"]["manifest_path"] != manifest_path):
        raise WorkflowFailure("package_review_output_paths_invalid")

    origin_inputs = {item["role"]: resolve_local_path(item["path"], require_exists=True)
                     for item in typed["manifest"]["inputs"]}
    origin_request_path = origin_inputs.get("request")
    if origin_request_path is None:
        raise WorkflowFailure("package_review_origin_request_invalid")
    origin_request = load_workflow_request(origin_request_path, "package_review_request")
    origin_digest = _sha(canonical_json(origin_request))
    if (typed["manifest"].get("request_sha256") != origin_digest
            or origin_request.get("stage_id") != typed["manifest"].get("stage_id")):
        raise WorkflowFailure("package_review_origin_request_invalid")
    current_digest = _sha(canonical_json(request))
    if origin_digest != current_digest:
        if kind != "package_review_submit":
            raise WorkflowFailure("package_review_request_binding_mismatch")
        origin_body = dict(origin_request)
        current_body = dict(request)
        origin_body.pop("stage_id", None)
        current_body.pop("stage_id", None)
        if (origin_request.get("stage_id") == request.get("stage_id")
                or _sha(canonical_json(origin_body)) != _sha(canonical_json(current_body))):
            raise WorkflowFailure("package_review_request_binding_mismatch")
    return actual_paths


def _replay_fixed_request(kind: str, node_record: dict[str, Any]) -> None:
    """Rebuild an existing stage through its fixed public CLI to recheck live inputs."""
    adapter = ADAPTERS[kind]
    request_path = resolve_local_path(str(node_record.get("request_path", "")), require_exists=True)
    script = Path(__file__).resolve().parent / adapter[0]
    argv = [sys.executable, "-X", "utf8", str(script)]
    request = load_json(request_path)
    if kind == "activity_record":
        argv.extend(["record", "--manifest", request["manifest_path"], "--event", request["event_path"]])
    else:
        if adapter[1]:
            argv.append(adapter[1])
        argv.extend(["--request", str(request_path)])
    process = subprocess.run(argv, cwd=Path(__file__).resolve().parents[1], capture_output=True,
                             text=True, encoding="utf-8", errors="replace", check=False)
    try:
        response = json.loads(process.stdout)
    except json.JSONDecodeError as error:
        raise WorkflowFailure("typed_replay_invalid") from error
    accepted = {"complete"}
    if kind == "activity_record":
        accepted = {"recorded", "duplicate"}
    elif kind == "activity_report":
        accepted = {"reported"}
    if process.returncode != 0 or response.get("status") not in accepted:
        raise WorkflowFailure("typed_replay_stale", response.get("code", "typed replay failed"))


def _validate_source_advance_public(node_record: dict[str, Any], manifest_path: Path, stage_manifest: Path) -> None:
    """Use the source-advance public validator to recompute committed scope."""
    request_dir = Path(node_record["request_path"]).parent
    validation_request = request_dir / "source-advance-validation.json"
    payload = {"schema_version": "1.0", "manifest_path": str(manifest_path),
               "stage_manifest_path": str(stage_manifest)}
    if not validation_request.exists():
        _atomic_write(validation_request, canonical_json(payload))
    elif load_json(validation_request) != payload:
        raise WorkflowFailure("source_validation_request_changed")
    script = Path(__file__).resolve().parent / "source_advance.py"
    result = subprocess.run([sys.executable, "-X", "utf8", str(script), "validate", "--request", str(validation_request)],
                           cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", check=False)
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise WorkflowFailure("source_advance_validation_invalid") from error
    if result.returncode != 0 or response.get("status") != "complete":
        raise WorkflowFailure("source_advance_typed_validation_failed")


def _verify_completed(node: dict[str, Any], record: dict[str, Any], manifest_path: Path) -> None:
    request_file = record.get("request_path")
    if not isinstance(request_file, str):
        raise WorkflowFailure("completed_request_missing")
    request_path = resolve_local_path(request_file, require_exists=True)
    request = load_json(request_path)
    if _sha(canonical_json(request)) != record.get("request_sha256"):
        raise WorkflowFailure("completed_request_changed")
    if node["command_kind"] in SOURCE_STAGE_TYPES and isinstance(record.get("output_paths"), dict):
        stage_manifest = manifest_path.parent / "source-stages" / request["stage_id"] / "stage-manifest.json"
        from source_contract import validate_stage
        typed = validate_stage(stage_manifest, expected_stage_type=SOURCE_STAGE_TYPES[node["command_kind"]])
        expected_paths = {name: str(path.resolve()) for name, path in typed["output_paths"].items()}
        expected_paths["stage-manifest.json"] = str(stage_manifest.resolve())
        if record["output_paths"] != expected_paths:
            raise WorkflowFailure("completed_output_path_changed")
    elif node["command_kind"] == "workflow_cache_inspect":
        _validate_cache_inspect_request(request, manifest_path)
        response_path = _cache_inspect_response_path(record).resolve()
        if record.get("output_paths") != {"response.json": str(response_path)}:
            raise WorkflowFailure("completed_output_path_changed")
    elif node["command_kind"] in {"package_review_submit", "package_review_status"}:
        actual_paths = _package_review_completed_paths(
            node["command_kind"], request, record, manifest_path)
        expected_paths = {name: str(path.resolve()) for name, path in actual_paths.items()}
        if record["output_paths"] != expected_paths:
            raise WorkflowFailure("completed_output_path_changed")
    elif node["command_kind"] == "quality_resume":
        actual_paths = _validate_quality_resume_completed(request, record, node["request"], manifest_path)
        expected_paths = {name: str(path.resolve()) for name, path in actual_paths.items()}
        if record.get("output_paths") != expected_paths:
            raise WorkflowFailure("completed_output_path_changed")
        actual = {name: hash_file(path) for name, path in actual_paths.items()}
        if not actual or actual != record.get("output_sha256", {}):
            raise WorkflowFailure("completed_output_changed")
        return
    elif node["command_kind"] in STAGE_TYPES and isinstance(record.get("output_paths"), dict):
        stage_manifest = manifest_path.parent / "workflow-stages" / request["stage_id"] / "stage-manifest.json"
        typed = validate_workflow_stage(stage_manifest, expected_stage_type=STAGE_TYPES[node["command_kind"]],
            allow_controlled_test=bool(request.get("allow_controlled_test", False)))
        expected_paths = {name: str(path.resolve()) for name, path in typed["output_paths"].items()}
        expected_paths["stage-manifest.json"] = str(stage_manifest.resolve())
        if record["output_paths"] != expected_paths:
            raise WorkflowFailure("completed_output_path_changed")
    actual = _node_output_hashes({**node, "request": request}, record, manifest_path)
    expected = record.get("output_sha256", {})
    if not actual or actual != expected:
        raise WorkflowFailure("completed_output_changed")


def _overall(record: dict[str, Any]) -> str:
    states = {item["status"] for item in record["nodes"]}
    if "failed" in states:
        return "failed"
    if "stale" in states:
        return "stale"
    if "blocked" in states:
        return "blocked"
    if "waiting_human" in states:
        return "waiting_human"
    if "waiting_model" in states:
        return "waiting_model"
    if states == {"complete"}:
        return "complete"
    return "pending"


def _response(status: str, code: str, request: dict[str, Any], record: dict[str, Any] | None = None,
              run_dir: Path | None = None, *, message: str = "") -> int:
    result: dict[str, Any] = {"status": status, "code": code,
        "output_files": [str(run_dir / "run-manifest.json")] if run_dir else [],
        "next_steps": [] if status == "complete" else ([message] if message else ["Inspect node states and resolve the reported wait, failure, or block."])}
    if record is not None:
        result["nodes"] = [{"node_id": item["node_id"], "command_kind": item["command_kind"],
                            "status": item["status"], "attempt": item["attempt"], "code": item["code"],
                            "cache_status": item.get("cache_status", "not_cacheable"), "cache_key": item.get("cache_key"),
                            "reused_from": item.get("reused_from"), "original_elapsed_ms": item.get("original_elapsed_ms"),
                            "lookup_elapsed_ms": item.get("lookup_elapsed_ms", 0), "adapter_elapsed_ms": item.get("adapter_elapsed_ms", 0),
                            "output_paths": item.get("output_paths", {})}
                           for item in record["nodes"]]
        result["run_manifest_path"] = str(run_dir / "run-manifest.json") if run_dir else ""
        if status in {"waiting_model", "waiting_human", "blocked", "failed", "stale"}:
            result["next_steps"] = [message] if message else ["Resolve the first non-complete node and resume this run."]
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return EXIT.get(status, 3)


def _acquire(run_dir: Path) -> Path:
    lock = run_dir / ".run.lock"
    if is_link_or_reparse(lock):
        raise WorkflowFailure("unsafe_run_lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise WorkflowFailure("run_lock_held") from error
    with os.fdopen(fd, "wb") as stream:
        stream.write(canonical_json({"pid": os.getpid(), "run_id": run_dir.name}))
        stream.flush()
        os.fsync(stream.fileno())
    return lock


def _dependency_ready(node: dict[str, Any], node_records: dict[str, dict[str, Any]], request_nodes: dict[str, dict[str, Any]]) -> bool:
    if node["command_kind"] == "quality_recheck":
        quality_request = node["request"]
        importing_model = ("model_task_stage_manifest_path" in quality_request
                           or "model_result_path" in quality_request)
        if not importing_model:
            return all(node_records[item]["status"] == "complete" for item in node["depends_on"])
        if (len(node["depends_on"]) != 1
                or node_records[node["depends_on"][0]]["status"] not in {"waiting_model", "complete"}
                or request_nodes[node["depends_on"][0]]["command_kind"] != "quality_recheck"):
            return False
        source_id = node["depends_on"][0]
        bound_refs = [reference for reference in node["input_refs"]
                      if reference.get("target_field") == "/model_task_stage_manifest_path"]
        result_path = quality_request.get("model_result_path")
        return (len(bound_refs) == 1 and bound_refs[0].get("node_id") == source_id
                and bound_refs[0].get("output_name") == "stage-manifest.json"
                and isinstance(result_path, str) and Path(result_path).is_file())
    if all(node_records[item]["status"] == "complete" for item in node["depends_on"]):
        return True
    import_kinds = {"translation_import", "requirements_import", "semantic_import"}
    if node["command_kind"] not in import_kinds:
        return False
    if not node["depends_on"] or not all(node_records[item]["status"] == "waiting_model" for item in node["depends_on"]):
        return False
    result_path = node["request"].get("result_path")
    return isinstance(result_path, str) and Path(result_path).is_file()


def _bound_output_map(node_record: dict[str, Any]) -> dict[str, str]:
    return dict(node_record.get("output_paths", {}))


def _execute_node(node: dict[str, Any], node_record: dict[str, Any], request: dict[str, Any],
                  all_nodes: dict[str, dict[str, Any]], all_records: dict[str, dict[str, Any]],
                  manifest_path: Path, run_dir: Path, record: dict[str, Any], record_path: Path) -> str:
    kind = node["command_kind"]
    if kind in UNAVAILABLE:
        node_record.update(status="blocked", exit_code=2, code="adapter_unavailable")
        _save_run(record_path, record)
        return "blocked"
    adapter = ADAPTERS[kind]
    attempt = int(node_record["attempt"]) + 1
    bound = _bind_request(node, {key: _bound_output_map(value) for key, value in all_records.items()},
                          all_nodes, manifest_path, attempt=attempt)
    external_inputs: dict[str, Any] = {}
    if kind == "quality_resume":
        try:
            materialized, external_inputs = _materialize_quality_resume_request(bound)
        except WorkflowFailure as error:
            node_record.update(status="failed", exit_code=3, code=error.code)
            _save_run(record_path, record)
            return "failed"
        if materialized is None:
            node_record.update(status="waiting_human", exit_code=2, code="reviewer_events_missing",
                request_path=None, output_paths={}, output_sha256={}, external_inputs={})
            _save_run(record_path, record)
            return "waiting_human"
        bound = materialized
    _schema(bound, adapter[2])
    node_dir = run_dir / "nodes" / node["node_id"] / f"attempt-{attempt:04d}"
    node_dir.mkdir(parents=True, exist_ok=False)
    request_path = node_dir / "request.json"
    _atomic_write(request_path, canonical_json(bound))
    node_record.update(status="running", attempt=attempt, request_sha256=_sha(canonical_json(bound)),
                       request_path=str(request_path), output_paths={}, output_sha256={},
                       external_inputs=external_inputs, exit_code=None, code="running")
    cache_status = "not_cacheable"
    cache_key: str | None = None
    key_material: dict[str, Any] | None = None
    lookup_elapsed = 0
    if request.get("cache_mode") == "read_write" and kind not in {"quality_recheck", "quality_resume"}:
        lookup_started = time.monotonic()
        try:
            import workflow_cache
            signed = workflow_cache.signature(command_kind=kind, request=bound, manifest_path=manifest_path)
            if signed is not None:
                cache_key, key_material = signed
                from quality_control import assert_quality_consumable
                assert_quality_consumable(manifest_path, stage_kind="source")
                cache_status, entry = workflow_cache.lookup(manifest_path.parent.parent, cache_key, key_material)
                if cache_status == "hit" and entry is not None:
                    original_request_path = resolve_local_path(entry["original_request_path"], require_exists=True)
                    original_record = {
                        "request_path": str(original_request_path),
                        "request_sha256": entry["original_request_sha256"],
                        "output_sha256": entry["output_sha256"],
                        "output_paths": entry["output_paths"],
                    }
                    if not is_within(original_request_path, manifest_path.parent.parent):
                        raise WorkflowFailure("cache_request_outside_job")
                    _verify_completed({**node, "request": bound}, original_record, manifest_path)
                    original_request = load_json(original_request_path)
                    if _sha(canonical_json(original_request)) != entry["original_request_sha256"]:
                        raise WorkflowFailure("cache_original_request_changed")
                    original_signature = workflow_cache.signature(
                        command_kind=kind, request=original_request, manifest_path=manifest_path)
                    if (original_signature is None or original_signature[0] != cache_key
                            or original_signature[1] != key_material):
                        raise WorkflowFailure("cache_original_signature_mismatch")
                    original_run_dir = original_request_path.parents[3]
                    if (original_request.get("stage_id") is None or entry["command_kind"] != kind
                            or original_run_dir.parent.name != "workflow-runs"
                            or original_run_dir.name != entry["original_run_id"]
                            or original_request_path.parents[1].name != entry["original_node_id"]):
                        raise WorkflowFailure("cache_execution_identity_invalid")
                    registration = validate_job_manifest(manifest_path)["manifest"]
                    if any(entry[field] != registration[field] for field in ("job_id", "input_identity", "source_sha256")):
                        raise WorkflowFailure("cache_job_identity_mismatch")
                    node_record.update(
                        status="complete", request_path=str(original_request_path),
                        request_sha256=entry["original_request_sha256"], cache_request_path=str(request_path),
                        cache_status="hit", cache_key=cache_key,
                        reused_from={"run_id": entry["original_run_id"], "node_id": entry["original_node_id"],
                                     "request_path": str(original_request_path)},
                        original_elapsed_ms=entry["original_elapsed_ms"], lookup_elapsed_ms=workflow_cache.elapsed_ms(lookup_started),
                        adapter_elapsed_ms=0, output_paths=entry["output_paths"], output_sha256=entry["output_sha256"],
                        exit_code=0, code="cache_hit")
                    _save_run(record_path, record)
                    return "complete"
        except (workflow_cache.CacheError, WorkflowFailure, WorkflowError, ContractError, OSError,
                ValueError, KeyError, TypeError) as error:
            error_code = getattr(error, "code", "")
            if error_code in {"quality_paused", "control_chain_invalid", "control_lock_held"}:
                node_record.update(status="blocked", cache_status="invalid", cache_key=cache_key,
                    cache_request_path=str(request_path), lookup_elapsed_ms=workflow_cache.elapsed_ms(lookup_started),
                    adapter_elapsed_ms=0, exit_code=2, code=error_code)
                _save_run(record_path, record)
                return "blocked"
            cache_status = "invalid" if cache_key else "not_cacheable"
        lookup_elapsed = workflow_cache.elapsed_ms(lookup_started)
    node_record.update(cache_status=cache_status, cache_key=cache_key, cache_request_path=str(request_path),
                       reused_from=None, original_elapsed_ms=None, lookup_elapsed_ms=lookup_elapsed,
                       adapter_elapsed_ms=0)
    _save_run(record_path, record)
    script = Path(__file__).resolve().parent / adapter[0]
    argv = [sys.executable, "-X", "utf8", str(script)]
    if kind == "activity_record":
        request = load_json(request_path)
        argv.extend(["record", "--manifest", request["manifest_path"], "--event", request["event_path"]])
    else:
        if adapter[1]:
            argv.append(adapter[1])
        argv.extend(["--request", str(request_path)])
    if not script.is_file():
        node_record.update(status="blocked", exit_code=2, code="adapter_unavailable")
        _save_run(record_path, record)
        return "blocked"
    adapter_started = time.monotonic()
    process = subprocess.run(argv, cwd=Path(__file__).resolve().parents[1], capture_output=True,
                             text=True, encoding="utf-8", errors="replace", check=False)
    try:
        child = json.loads(process.stdout)
    except json.JSONDecodeError:
        child = {}
    status = child.get("status")
    code = child.get("code", "command_output_invalid")
    if process.returncode == 0 and status in {"complete", "ready", "recorded", "duplicate", "reported"}:
        try:
            if adapter[3] in {"quality_status", "quality_record", "activity_record"}:
                _atomic_write(node_dir / "response.json", canonical_json(child))
            if adapter[3] == "workflow_cache_inspect":
                _validate_cache_inspect_request(bound, manifest_path)
                snapshot = _validate_cache_inspect_response(child)
                response_path = node_dir / "response.json"
                _atomic_write(response_path, snapshot)
                actual_paths = {"response.json": response_path}
                hashes = {"response.json": hash_file(response_path)}
            elif adapter[3] == "quality_resume":
                actual_paths = _validate_quality_resume_completed(bound, node_record, node["request"], manifest_path)
                listed = child.get("output_files")
                allowed = {str(path.resolve()) for path in actual_paths.values()}
                if (child.get("code") not in {"resumed", "idempotent_resume"}
                        or not isinstance(listed, list) or not listed
                        or any(str(resolve_local_path(value, require_exists=True)) not in allowed for value in listed)
                        or str(resolve_local_path(listed[0], require_exists=True))
                            != str(actual_paths["event.json"].resolve())):
                    raise WorkflowFailure("quality_resume_output_paths_mismatch")
                hashes = {name: hash_file(path) for name, path in actual_paths.items()}
            elif adapter[3] in {"package_review_submit", "package_review_status"}:
                actual_paths = _package_review_completed_paths(
                    kind, bound, node_record, manifest_path, child.get("output_files"))
                hashes = {name: hash_file(path) for name, path in actual_paths.items()}
            else:
                hashes = _node_output_hashes({**node, "request": bound}, node_record, manifest_path)
                paths = _output_paths({**node, "request": bound}, manifest_path)
                actual_paths = {}
            if adapter[3] == "registration":
                actual_paths = {name: path for name, path in paths.items() if path.is_file()}
            elif adapter[3] not in {"package_review_submit", "package_review_status", "workflow_cache_inspect", "quality_resume"}:
                if adapter[3] == "quality_status":
                    actual_paths = {"response.json": node_dir / "response.json"}
                elif adapter[3] == "quality_record":
                    actual_paths = {name: path for name, path in paths.items() if path.is_file()}
                elif adapter[3] == "activity_record":
                    actual_paths = {"response.json": node_dir / "response.json"}
                elif adapter[3] == "activity_report":
                    actual_paths = {name: path for name, path in paths.items() if path.is_file()}
                stage_manifest = next((path for name, path in paths.items() if name == "stage-manifest.json"), None)
                if stage_manifest and stage_manifest.is_file():
                    if adapter[3] in SOURCE_STAGE_TYPES:
                        from source_contract import validate_stage
                        typed = validate_stage(stage_manifest, expected_stage_type=SOURCE_STAGE_TYPES[adapter[3]])
                        if adapter[3] == "source_review":
                            from source_review import load_review_stage
                            load_review_stage(stage_manifest)
                    else:
                        stage_type = STAGE_TYPES.get(adapter[3])
                        if stage_type:
                            typed = validate_workflow_stage(stage_manifest, expected_stage_type=stage_type,
                                allow_controlled_test=bool(bound.get("allow_controlled_test", False)))
                        else:
                            typed = None
                    if typed:
                        actual_paths = {name: path for name, path in typed.get("output_paths", {}).items()}
                        actual_paths["stage-manifest.json"] = stage_manifest
            if not hashes or not actual_paths:
                raise WorkflowFailure("typed_output_missing")
            state = "complete"
            if adapter[3] in {"task_export", "requirements_export", "semantic_export"}:
                task_status_path = actual_paths.get("task-status.json")
                if task_status_path and load_json(task_status_path).get("status") == "waiting_model":
                    state = "waiting_model"
            node_record.update(status=state, output_paths={key: str(value) for key, value in actual_paths.items()},
                               output_sha256={key: hash_file(value) for key, value in actual_paths.items()},
                               exit_code=process.returncode, code=code)
        except (WorkflowFailure, WorkflowError, ContractError, OSError, ValueError, KeyError, TypeError) as error:
            state = "stale" if getattr(error, "code", "") in {"source_hash_mismatch", "policy_hash_mismatch", "completed_output_changed"} else "failed"
            node_record.update(status=state, exit_code=process.returncode, code=getattr(error, "code", "typed_validation_failed"))
    elif process.returncode == 2 and adapter[3] == "quality_recheck":
        try:
            stage_path = manifest_path.parent / "workflow-stages" / bound["stage_id"] / "stage-manifest.json"
            if child.get("stage_manifest") != str(stage_path):
                raise WorkflowFailure("quality_recheck_stage_path_mismatch")
            typed, report = _validate_quality_recheck_stage(bound, node_record, manifest_path)
            if report["status"] == "waiting_model" and code == "waiting_model":
                state = "waiting_model"
            elif report["status"] == "awaiting_human_review" and code == "recheck_requires_review":
                state = "waiting_human"
            else:
                raise WorkflowFailure("quality_recheck_wait_response_mismatch")
            actual_paths = dict(typed["output_paths"])
            actual_paths["stage-manifest.json"] = stage_path
            listed = child.get("output_files")
            expected_listed = {str(path.resolve()) for name, path in typed["output_paths"].items()}
            if (not isinstance(listed, list)
                    or {str(resolve_local_path(value, require_exists=True)) for value in listed} != expected_listed):
                raise WorkflowFailure("quality_recheck_output_paths_mismatch")
            node_record.update(status=state, output_paths={name: str(path.resolve()) for name, path in actual_paths.items()},
                output_sha256={name: hash_file(path) for name, path in actual_paths.items()}, exit_code=2, code=code)
        except (WorkflowFailure, WorkflowError, ContractError, OSError, ValueError, KeyError, TypeError) as error:
            state = "failed"
            node_record.update(status="failed", exit_code=2,
                               code=getattr(error, "code", "quality_recheck_typed_validation_failed"))
    elif process.returncode == 2:
        state = "waiting_model" if code in {"waiting_model", "trace_record_missing"} else "waiting_human" if code == "waiting_human" else "blocked"
        node_record.update(status=state, exit_code=2, code=code)
    elif process.returncode == 4:
        state = "stale"
        node_record.update(status=state, exit_code=4, code=code)
    else:
        state = "failed"
        node_record.update(status=state, exit_code=process.returncode, code=code)
    adapter_elapsed = max(0, int((time.monotonic() - adapter_started) * 1000))
    node_record["adapter_elapsed_ms"] = adapter_elapsed
    if state == "complete" and cache_status == "miss" and cache_key and key_material is not None:
        try:
            import workflow_cache
            registration = validate_job_manifest(manifest_path)["manifest"]
            entry = {
                "schema_version": "1.0", "cache_key": cache_key, "key_material": key_material,
                "job_id": registration["job_id"], "input_identity": registration["input_identity"],
                "source_sha256": registration["source_sha256"], "command_kind": kind,
                "original_run_id": request["run_id"], "original_node_id": node["node_id"],
                "original_request_path": str(request_path), "original_request_sha256": node_record["request_sha256"],
                "original_elapsed_ms": adapter_elapsed,
                "output_paths": node_record["output_paths"], "output_sha256": node_record["output_sha256"],
            }
            entry["manifest_sha256"] = _self_hash(entry)
            _schema(entry, "workflow_cache_entry")
            if not workflow_cache.store(manifest_path.parent.parent, entry):
                node_record["cache_status"] = "miss"
        except (WorkflowFailure, WorkflowError, ContractError, workflow_cache.CacheError,
                OSError, ValueError, KeyError, TypeError):
            node_record["cache_status"] = "invalid"
    _save_run(record_path, record)
    return state


def _drive(request_path: Path, command: str, through: str | None) -> int:
    request = load_workflow_request(request_path, "workflow_request")
    root, _, _ = _job_scope(request)
    order = _dag(request)
    root_manifest = resolve_local_path(request["manifest_path"], require_exists=True) if request.get("manifest_path") else None
    manifest_path, _ = _validate_plan_inputs(request, order, root, root_manifest)
    run_dir = _run_dir(root, request["run_id"])
    plan, record = _load_run(run_dir, request)
    record_path = run_dir / "run-manifest.json"
    if through and through not in {node["node_id"] for node in order}:
        raise WorkflowFailure("unknown_checkpoint_node")
    lock = _acquire(run_dir)
    try:
        request_nodes = {node["node_id"]: node for node in order}
        node_records = {item["node_id"]: item for item in record["nodes"]}
        for node in order:
            item = node_records[node["node_id"]]
            if (node["command_kind"] == "quality_resume" and item["status"] == "waiting_human"
                    and item.get("code") == "reviewer_events_missing" and item.get("attempt") == 0):
                continue
            if item["status"] in {"complete", "waiting_model", "waiting_human"}:
                try:
                    _verify_completed(node, item, manifest_path)
                    _promote_quality_resolution(node, item, manifest_path)
                except (WorkflowFailure, WorkflowError, ContractError, OSError, ValueError, KeyError, TypeError) as error:
                    item.update(status="stale", code=getattr(error, "code", "completed_output_changed"))
                    _save_run(record_path, record)
            if item["status"] == "running":
                # A prior process stopped after claiming this attempt. Preserve its files and use a fresh identity.
                item.update(status="pending", code="interrupted_attempt_retained")
                _save_run(record_path, record)
        reached = False
        for node in order:
            item = node_records[node["node_id"]]
            if item["status"] == "complete" or item["status"] in {"blocked", "failed", "stale"}:
                if node["node_id"] == through:
                    reached = True
                    break
                continue
            if item["status"] in {"waiting_model", "waiting_human"}:
                if (node["command_kind"] == "quality_resume" and item["code"] == "reviewer_events_missing"
                        and item["attempt"] == 0):
                    event_path = resolve_local_path(node["request"]["reviewer_events_path"])
                    if event_path.is_file() and not is_link_or_reparse(event_path):
                        item.update(status="pending", code="reviewer_events_available")
                    else:
                        continue
                else:
                    continue
            if item["status"] == "waiting_model":
                # Preserve the exported task and its attempt identity while an
                # external producer works. A dependent import owns resumption.
                continue
            if not _dependency_ready(node, node_records, request_nodes):
                if item["status"] == "pending" and any(node_records[dep]["status"] in {"failed", "blocked", "stale"} for dep in node["depends_on"]):
                    item.update(status="blocked", code="dependency_not_complete")
                    _save_run(record_path, record)
                continue
            state = _execute_node(node, item, request, request_nodes, node_records, manifest_path,
                                  run_dir, record, record_path)
            if node["node_id"] == through:
                reached = True
                break
            if state in {"failed", "blocked", "stale"}:
                # Independent branches may still make progress; dependents will be blocked by their typed edges.
                continue
        for node in order:
            item = node_records[node["node_id"]]
            if item["status"] != "waiting_model":
                continue
            consumers = [candidate for candidate in order if node["node_id"] in candidate["depends_on"]
                         and candidate["command_kind"] in {"translation_import", "requirements_import", "semantic_import", "quality_recheck"}]
            completed_consumers = []
            for consumer in consumers:
                consumer_record = node_records[consumer["node_id"]]
                if consumer["command_kind"] == "quality_recheck":
                    refs = [reference for reference in consumer["input_refs"]
                            if reference.get("target_field") == "/model_task_stage_manifest_path"]
                    if (consumer_record["status"] not in {"waiting_human", "complete"} or len(refs) != 1
                            or refs[0].get("node_id") != node["node_id"]
                            or refs[0].get("output_name") != "stage-manifest.json"
                            or consumer_record.get("request_path") is None):
                        continue
                    imported_request = load_workflow_request(
                        resolve_local_path(consumer_record["request_path"], require_exists=True),
                        "quality_control_recheck_request")
                    if imported_request.get("model_task_stage_manifest_path") != item["output_paths"].get("stage-manifest.json"):
                        continue
                    try:
                        _, imported_report = _validate_quality_recheck_stage(imported_request, consumer_record, manifest_path)
                    except (WorkflowFailure, WorkflowError, ContractError, OSError, ValueError, KeyError, TypeError):
                        continue
                    if imported_report.get("status") != "awaiting_human_review":
                        continue
                elif consumer_record["status"] != "complete":
                    continue
                completed_consumers.append(consumer)
            if consumers and len(completed_consumers) == len(consumers):
                item.update(status="complete", code="model_result_imported")
        record["status"] = "pending" if through and reached else _overall(record)
        _save_run(record_path, record)
        status = record["status"]
        code = "checkpoint_reached" if through and reached and status != "complete" else status
        message = "Checkpoint saved; resume this run to continue pending nodes." if code == "checkpoint_reached" else ""
        return _response(status, code, request, record, run_dir, message=message)
    finally:
        try:
            lock.unlink()
        except FileNotFoundError:
            pass


def _status(request_path: Path) -> int:
    request = load_workflow_request(request_path, "workflow_request")
    root, _, _ = _job_scope(request)
    run_dir = _run_dir(root, request["run_id"])
    _, record = _load_run(run_dir, request)
    order = _dag(request)
    root_manifest = resolve_local_path(request["manifest_path"], require_exists=True) if request.get("manifest_path") else None
    manifest_path, _ = _validate_plan_inputs(request, order, root, root_manifest)
    nodes = {node["node_id"]: node for node in order}
    for item in record["nodes"]:
        if (item["command_kind"] == "quality_resume" and item["status"] == "waiting_human"
                and item.get("code") == "reviewer_events_missing" and item.get("attempt") == 0):
            continue
        if item["status"] in {"complete", "waiting_model", "waiting_human"}:
            try:
                _verify_completed(nodes[item["node_id"]], item, manifest_path)
                _promote_quality_resolution(nodes[item["node_id"]], item, manifest_path)
            except (WorkflowFailure, WorkflowError, ContractError, OSError, ValueError, KeyError, TypeError):
                item["status"] = "stale"
                item["code"] = "completed_output_changed"
    _promote_quality_model_export(order, {item["node_id"]: item for item in record["nodes"]}, manifest_path)
    record["status"] = _overall(record)
    return _response(record["status"], "status", request, record, run_dir)


def _error_response(error: Exception) -> int:
    code = getattr(error, "code", "workflow_error")
    status = "blocked" if code in {"adapter_unavailable", "job_root_not_allowed", "unsafe_job_root", "source_scope_overlap", "run_lock_held", "registration_required"} else "stale" if code in {"run_request_mismatch", "run_manifest_corrupt"} else "rejected"
    result = {"status": status, "code": code, "output_files": [], "next_steps": [str(error) or "Review the workflow request and local policy."]}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return EXIT[status]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run", "resume", "status"):
        sub = commands.add_parser(name)
        sub.add_argument("--request", required=True, type=Path)
        if name in {"run", "resume"}:
            sub.add_argument("--through", help="save a resumable checkpoint after this node")
    args = parser.parse_args(argv)
    try:
        request_path = resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd() / args.request), require_exists=True)
        if args.command == "plan":
            return _plan(request_path)
        if args.command in {"run", "resume"}:
            return _drive(request_path, args.command, args.through)
        return _status(request_path)
    except (WorkflowFailure, WorkflowError, ContractError, OSError, ValueError, KeyError, TypeError) as error:
        return _error_response(error)


if __name__ == "__main__":
    raise SystemExit(main())
