"""Safely inspect and transact draft audit packages in an approved review Vault."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import subprocess
import uuid
from typing import Any

from audit_bundle import load_bundle_stage
from job_contract import (ContractError, canonical_json, hash_file, is_link_or_reparse,
    is_within, load_json, paths_overlap, resolve_local_path, validate_policy)
from json_io import configure_utf8_output
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_workflow_document,
    validate_workflow_stage)


EXIT = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}
REPORT_NAME = {"plan": "plan-report.json", "apply": "apply-report.json",
               "verify": "verify-report.json", "rollback": "rollback-report.json"}
STAGE_TYPE = {"plan": "review_vault_plan", "apply": "review_vault_apply",
              "verify": "review_vault_verify", "rollback": "review_vault_rollback"}
DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10))}


class ReviewVaultError(WorkflowError):
    def __init__(self, status: str, code: str, message: str, next_step: str):
        super().__init__(code, message)
        self.status = status
        self.next_step = next_step


def _say(status: str, code: str, files: list[str] | None = None,
         next_steps: list[str] | None = None) -> int:
    print(json.dumps({"status": status, "code": code, "output_files": files or [],
                      "next_steps": next_steps or []}, ensure_ascii=False, sort_keys=True))
    return EXIT[status]


def _hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(str(left.resolve())).casefold() == os.path.normcase(str(right.resolve())).casefold()


def _safe_relative(value: Any) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value:
        raise ReviewVaultError("rejected", "unsafe_target_scope", "A Vault path must use safe relative POSIX components.",
                               "Choose a relative path without drive, root, traversal, or backslash components.")
    windows = PureWindowsPath(value)
    relative = PurePosixPath(value)
    if windows.is_absolute() or windows.drive or relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise ReviewVaultError("rejected", "unsafe_target_scope", "A Vault path must stay below the configured review root.",
                               "Choose a safe relative target scope and retry.")
    if any(part.endswith((".", " ")) or part.split(".", 1)[0].upper() in DEVICE_NAMES for part in relative.parts):
        raise ReviewVaultError("rejected", "unsafe_target_scope", "A Vault path contains a reserved Windows component.",
                               "Choose a path without reserved device names or trailing dots/spaces.")
    return relative


def _inside(root: Path, relative: str | PurePosixPath, *, require_file: bool = False) -> Path:
    rel = _safe_relative(relative.as_posix() if isinstance(relative, PurePosixPath) else relative)
    root = resolve_local_path(str(root), require_exists=True)
    current = root
    for part in rel.parts:
        current = current / part
        if is_link_or_reparse(current):
            raise ReviewVaultError("rejected", "unsafe_reparse_path", "A Vault path contains a symbolic link or reparse point.",
                                   "Remove the link/reparse point from the review path and retry.")
    resolved = current.resolve(strict=False)
    if not is_within(resolved, root):
        raise ReviewVaultError("rejected", "path_outside_review_root", "A target resolves outside the approved review root.",
                               "Choose a path contained by the exact approved review root.")
    if require_file and (not resolved.is_file() or is_link_or_reparse(resolved)):
        raise ReviewVaultError("rejected", "review_file_missing", "A required regular review file is missing.",
                               "Restore the expected review file and retry.")
    return resolved


def _safe_stage_source(path: Path, bundle_dir: Path) -> Path:
    source = resolve_local_path(str(path), require_exists=True)
    if not is_within(source, bundle_dir) or not source.is_file() or is_link_or_reparse(source):
        raise ReviewVaultError("rejected", "unsafe_bundle_file", "A bundle file is missing, linked, or outside its committed stage.",
                               "Regenerate the audit bundle and retry with its committed stage manifest.")
    return source


def _load_context(command: str, request: dict[str, Any], request_path: Path) -> dict[str, Any]:
    if command == "plan" and request["allow_write"]:
        raise ReviewVaultError("rejected", "plan_write_forbidden", "Plan is read-only for the review Vault.",
                               "Set allow_write to false for plan.")
    if command in {"apply", "rollback"} and not request["allow_write"]:
        raise ReviewVaultError("blocked", "write_not_authorized", "This operation requires explicit allow_write=true.",
                               "Set allow_write=true only for the exact authorized review Vault operation.")
    if command == "verify" and request["allow_write"]:
        raise ReviewVaultError("rejected", "verify_write_forbidden", "Verify never writes the review Vault.",
                               "Set allow_write to false for verify.")
    if command in {"verify", "rollback"} and not request.get("transaction_stage_manifest_path"):
        raise ReviewVaultError("rejected", "transaction_stage_required", "Verify and rollback require a committed apply transaction.",
                               "Provide transaction_stage_manifest_path from a completed apply operation.")

    manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
    bundle_manifest_path = resolve_local_path(request["bundle_stage_manifest_path"], require_exists=True)
    policy_path = resolve_local_path(request["policy_path"], require_exists=True)
    bundle = load_bundle_stage(bundle_manifest_path, allow_controlled_test=request["allow_controlled_test"])
    job = bundle["stage"]["job"]
    if manifest_path != job["manifest_path"]:
        raise ReviewVaultError("rejected", "bundle_job_mismatch", "The request manifest does not match the committed bundle job.",
                               "Use the manifest bound to the audit bundle stage.")
    registration = job["registration"]
    job_manifest = registration["manifest"]
    bound_policy = resolve_local_path(job_manifest["policy_path"], require_exists=True)
    if policy_path != bound_policy:
        raise ReviewVaultError("rejected", "policy_not_job_bound", "The request policy is not the policy registered for this job.",
                               "Use the exact policy_path bound by the registered job manifest.")
    policy = load_json(policy_path)
    roots = validate_policy(policy)
    review_root = resolve_local_path(request["review_vault_root"], require_exists=True)
    if not review_root.is_dir() or not any(_same_path(review_root, allowed) for allowed in roots["review_vault_roots"]):
        raise ReviewVaultError("rejected", "review_root_not_allowed", "The requested Vault root is not an exact configured review_vault_roots entry.",
                               "Select an explicitly configured independent review Vault root.")
    source_dir = resolve_local_path(job_manifest["source_pdf"], require_exists=True).parent
    job_dir = job["job_dir"]
    if any(paths_overlap(review_root, protected) for protected in
           [*roots["job_roots"], *roots["production_roots"], source_dir, job_dir]):
        raise ReviewVaultError("rejected", "review_root_overlap", "The requested review Vault overlaps a protected source, job, or production path.",
                               "Configure a separate independent review Vault root.")
    scope = _safe_relative(request["target_scope"])
    target_dir = _inside(review_root, scope)
    if target_dir.exists() and not target_dir.is_dir():
        raise ReviewVaultError("conflict", "target_scope_conflict", "The target scope exists as a non-directory.",
                               "Choose a free relative target scope.")
    if request["allow_controlled_test"] and bundle["input_kind"] != "synthetic":
        raise ReviewVaultError("rejected", "controlled_test_forbidden", "Controlled review Vault execution requires synthetic bundle inputs.",
                               "Use synthetic fixtures for controlled-test runs.")
    test_only = bool(bundle["test_only"] or request["allow_controlled_test"])
    bundle_dir = bundle_manifest_path.parent.resolve(strict=True)
    staged_files: list[dict[str, Any]] = []
    casefolded: set[str] = set()
    for source_rel, raw_path in sorted(bundle["files"].items()):
        if not source_rel.startswith("staging/"):
            continue
        rel = _safe_relative(source_rel[len("staging/"):])
        source = _safe_stage_source(raw_path, bundle_dir)
        source_hash = hash_file(source)
        folded = (scope / rel).as_posix().casefold()
        if folded in casefolded:
            raise ReviewVaultError("conflict", "casefold_target_collision", "Bundle paths collide on a case-insensitive Vault filesystem.",
                                   "Resolve case-folded target path collisions in the audit bundle.")
        casefolded.add(folded)
        for attachment in bundle["bundle"].get("attachments", []):
            if attachment.get("path") == source_rel:
                attachment_source = resolve_local_path(attachment["source_path"], require_exists=True)
                if hash_file(attachment_source) != attachment.get("sha256") or source_hash != attachment.get("sha256"):
                    raise ReviewVaultError("conflict", "attachment_hash_mismatch", "A declared bundle attachment no longer matches its SHA-256.",
                                           "Regenerate the bundle with verified attachment bytes.")
        vault_rel = scope / rel
        destination = _inside(review_root, vault_rel)
        before_hash: str | None = None
        action = "create"
        if destination.exists():
            if not destination.is_file():
                action = "conflict"
            else:
                before_hash = hash_file(destination)
                action = "same" if before_hash == source_hash else "conflict"
        staged_files.append({"path": vault_rel.as_posix(), "source_path": str(source), "sha256": source_hash,
                             "before_sha256": before_hash, "action": action})
    if not staged_files:
        raise ReviewVaultError("rejected", "bundle_staging_empty", "The committed bundle contains no files under staging/.",
                               "Regenerate a complete audit bundle with staging files.")
    return {"request": request, "request_path": request_path, "manifest_path": manifest_path,
            "bundle_manifest_path": bundle_manifest_path, "bundle": bundle, "job": job,
            "job_manifest": job_manifest, "job_dir": job_dir, "policy_path": policy_path,
            "policy": policy, "roots": roots, "review_root": review_root, "scope": scope,
            "vault_name": request["vault_name"], "executable": request.get("obsidian_executable", "obsidian"),
            "test_only": test_only, "files": staged_files}


def _report(ctx: dict[str, Any], command: str, status: str, code: str,
            files: list[dict[str, Any]], next_steps: list[str], **extra: Any) -> dict[str, Any]:
    result = {"schema_version": "1.0", "command": command, "status": status, "code": code,
        "job_id": ctx["job_manifest"]["job_id"], "stage_id": ctx["request"]["stage_id"],
        "review_vault_root": str(ctx["review_root"]), "target_scope": ctx["scope"].as_posix(),
        "bundle_stage_manifest_path": str(ctx["bundle_manifest_path"]), "files": files,
        "user_materials": [], "test_only": ctx["test_only"], "next_steps": next_steps}
    result.update(extra)
    validate_workflow_document(result, "review_vault_report")
    return result


def _stage_inputs(ctx: dict[str, Any], extra_inputs: dict[str, Path] | None = None) -> list[dict[str, str]]:
    paths = {"request": ctx["request_path"], "job_manifest": ctx["manifest_path"],
             "bundle_stage_manifest": ctx["bundle_manifest_path"], "job_policy": ctx["policy_path"]}
    paths.update(extra_inputs or {})
    inputs = []
    for role, raw_path in sorted(paths.items()):
        path = resolve_local_path(str(raw_path), require_exists=True)
        if not path.is_file() or is_link_or_reparse(path):
            raise ReviewVaultError("rejected", "unsafe_input_file", "A workflow input is not a regular file.",
                                   "Provide regular committed request and workflow input files.")
        inputs.append({"role": role, "path": str(path), "sha256": hash_file(path)})
    return inputs


def _commit_report(ctx: dict[str, Any], command: str, report: dict[str, Any],
                   extra_outputs: dict[str, bytes] | None = None,
                   extra_inputs: dict[str, Path] | None = None) -> list[str]:
    output_bytes = {REPORT_NAME[command]: canonical_json(report)}
    if extra_outputs:
        output_bytes.update(extra_outputs)
    output_records = [{"path": name, "sha256": _hash_bytes(contents)} for name, contents in output_bytes.items()]
    record = build_workflow_stage_record(job=ctx["job"], stage_id=ctx["request"]["stage_id"],
        stage_type=STAGE_TYPE[command], request=ctx["request"], inputs=_stage_inputs(ctx, extra_inputs),
        outputs=output_records)
    stage_dir = resolve_workflow_stage_directory(ctx["job"], ctx["request"]["stage_id"])
    commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=output_bytes)
    return [*output_bytes.keys(), "stage-manifest.json"]


def plan(request: dict[str, Any], request_path: Path) -> int:
    ctx = _load_context("plan", request, request_path)
    conflicts = any(item["action"] == "conflict" for item in ctx["files"])
    status = "conflict" if conflicts else "complete"
    code = "existing_content_conflict" if conflicts else "plan_ready"
    next_steps = ["Resolve target conflicts and retry with a new stage_id."] if conflicts else []
    report = _report(ctx, "plan", status, code, ctx["files"], next_steps)
    output_files = _commit_report(ctx, "plan", report)
    return _say(status, code, output_files, next_steps)


def _transaction_root(ctx: dict[str, Any]) -> Path:
    job_dir = resolve_local_path(str(ctx["job_dir"]), require_exists=True)
    root = job_dir / "review-vault-transactions"
    if is_link_or_reparse(root):
        raise ReviewVaultError("rejected", "unsafe_transaction_path", "The transaction directory is a link or reparse point.",
                               "Remove the unsafe transaction path and retry.")
    if not root.exists():
        root.mkdir(exist_ok=False)
    if not root.is_dir() or not is_within(root.resolve(), job_dir.resolve()):
        raise ReviewVaultError("rejected", "unsafe_transaction_path", "The transaction directory is outside the registered job.",
                               "Restore the job transaction directory and retry.")
    return root


def _acquire_lock(ctx: dict[str, Any], transaction_id: str) -> tuple[Path, str]:
    root = _transaction_root(ctx)
    lock = root / "apply.lock"
    if is_link_or_reparse(lock):
        raise ReviewVaultError("blocked", "transaction_lock_unsafe", "The transaction lock path is unsafe.",
                               "Inspect the existing lock path manually before retrying.")
    token = json.dumps({"transaction_id": transaction_id, "pid": os.getpid()}, sort_keys=True).encode("utf-8")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise ReviewVaultError("blocked", "transaction_locked", "Another or interrupted review Vault transaction holds the job lock.",
                               "Inspect the immutable journal and lock owner before manual recovery.") from error
    with os.fdopen(fd, "wb") as stream:
        stream.write(token)
        stream.flush()
        os.fsync(stream.fileno())
    return lock, _hash_bytes(token)


def _release_lock(lock: Path, expected_hash: str) -> bool:
    if is_link_or_reparse(lock) or not lock.is_file() or hash_file(lock) != expected_hash:
        return False
    lock.unlink()
    return not lock.exists()


def _append_journal(path: Path, event: dict[str, Any]) -> str:
    if is_link_or_reparse(path):
        raise ReviewVaultError("blocked", "transaction_journal_unsafe", "The transaction journal became a link or reparse point.",
                               "Preserve the lock and inspect the transaction journal manually.")
    line = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    with path.open("ab") as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())
    return hash_file(path)


def _new_journal(ctx: dict[str, Any], transaction_id: str, files: list[dict[str, Any]]) -> tuple[Path, str]:
    root = _transaction_root(ctx)
    path = root / f"{transaction_id}.jsonl"
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        event = {"event": "transaction_started", "transaction_id": transaction_id,
                 "bundle_stage_manifest_path": str(ctx["bundle_manifest_path"]),
                 "review_vault_root": str(ctx["review_root"]), "target_scope": ctx["scope"].as_posix(),
                 "files": [{"path": item["path"], "before_sha256": item["before_sha256"], "sha256": item["sha256"]}
                           for item in files]}
        stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    return path, hash_file(path)


def _cli_run(args: list[str], *, binary_output: bool = False) -> subprocess.CompletedProcess[Any]:
    kwargs: dict[str, Any] = {"capture_output": True, "timeout": 20, "check": False}
    if not binary_output:
        kwargs.update({"text": True, "encoding": "utf-8", "errors": "replace"})
    return subprocess.run(args, **kwargs)


def _cli_preflight(ctx: dict[str, Any]) -> None:
    binary = ctx["executable"]
    try:
        help_result = _cli_run([binary, "help"])
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ReviewVaultError("blocked", "obsidian_cli_unavailable", "The configured local Obsidian CLI is unavailable.",
                               "Configure an already available Obsidian CLI and retry.") from error
    capabilities = (str(help_result.stdout) + str(help_result.stderr)).casefold()
    if help_result.returncode != 0 or not all(word in capabilities for word in ("read", "vault", "info")):
        raise ReviewVaultError("blocked", "obsidian_cli_unavailable", "Obsidian CLI help did not prove read/vault/info support.",
                               "Configure a CLI that supports help, vault info, and read.")
    try:
        info = _cli_run([binary, f"vault={ctx['vault_name']}", "info"])
        if 'command "info" not found' in (str(info.stdout) + str(info.stderr)).casefold():
            info = _cli_run([binary, f"vault={ctx['vault_name']}", "vault", "info=path"])
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ReviewVaultError("blocked", "obsidian_cli_unavailable", "Obsidian CLI root probe failed.",
                               "Configure the named review Vault in the local Obsidian CLI.") from error
    reported = str(info.stdout).strip().replace("\\", "/").rstrip("/").casefold()
    expected = str(ctx["review_root"]).replace("\\", "/").rstrip("/").casefold()
    if info.returncode != 0 or reported != expected:
        raise ReviewVaultError("blocked", "obsidian_root_mismatch", "Obsidian CLI did not report the exact configured review Vault root.",
                               "Verify the explicit vault_name-to-root mapping before retrying.")


def _cli_read(ctx: dict[str, Any], relative: str) -> bytes:
    safe = _safe_relative(relative).as_posix()
    try:
        result = _cli_run([ctx["executable"], f"vault={ctx['vault_name']}", "read", f"path={safe}"], binary_output=True)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ReviewVaultError("blocked", "obsidian_cli_unavailable", "Obsidian CLI could not read a requested Vault file.",
                               "Restore CLI read access and retry verification.") from error
    if result.returncode != 0:
        raise ReviewVaultError("blocked", "obsidian_cli_read_failed", "Obsidian CLI returned a failed read.",
                               "Inspect the CLI error and retry after restoring read access.")
    data = result.stdout if isinstance(result.stdout, bytes) else str(result.stdout).encode("utf-8")
    return data


def _transaction_manifest(ctx: dict[str, Any], transaction_id: str, state: str,
                          files: list[dict[str, Any]], created_directories: list[str],
                          journal: Path | None, journal_hash: str | None) -> dict[str, Any]:
    value: dict[str, Any] = {"schema_version": "1.0", "transaction_id": transaction_id, "state": state,
        "job_id": ctx["job_manifest"]["job_id"], "bundle_stage_manifest_path": str(ctx["bundle_manifest_path"]),
        "review_vault_root": str(ctx["review_root"]), "target_scope": ctx["scope"].as_posix(),
        "vault_name": ctx["vault_name"], "files": files, "created_directories": created_directories,
        "test_only": ctx["test_only"],
        "provenance": {"input_kind": ctx["bundle"]["input_kind"], "execution_kind": ctx["bundle"]["execution_kind"]}}
    if journal is not None and journal_hash is not None:
        value["journal_path"] = str(journal)
        value["journal_sha256"] = journal_hash
    validate_workflow_document(value, "review_vault_transaction_manifest")
    return value


def _commit_apply_result(ctx: dict[str, Any], report: dict[str, Any], transaction: dict[str, Any],
                         extra_inputs: dict[str, Path] | None = None) -> list[str]:
    return _commit_report(ctx, "apply", report,
        {"transaction-manifest.json": canonical_json(transaction)}, extra_inputs)


def _existing_apply_stage(ctx: dict[str, Any]) -> int | None:
    stage_dir = resolve_workflow_stage_directory(ctx["job"], ctx["request"]["stage_id"])
    if not stage_dir.exists():
        return None
    if is_link_or_reparse(stage_dir) or not stage_dir.is_dir() or not is_within(stage_dir.resolve(), ctx["job_dir"]):
        raise ReviewVaultError("conflict", "stage_incomplete", "The requested apply stage path exists but is unsafe or incomplete.",
                               "Preserve the stage directory and use a new stage_id after inspection.")
    stage_path = stage_dir / "stage-manifest.json"
    if not stage_path.is_file() or is_link_or_reparse(stage_path):
        raise ReviewVaultError("conflict", "stage_incomplete", "The requested apply stage has no valid committed manifest.",
                               "Preserve the partial stage and use a new stage_id after inspection.")
    try:
        stage = validate_workflow_stage(stage_path, expected_stage_type="review_vault_apply",
            allow_controlled_test=ctx["request"]["allow_controlled_test"])
    except WorkflowError as error:
        raise ReviewVaultError("conflict", "stage_incomplete", "The existing apply stage is not a valid committed stage.",
                               "Preserve the stage and use a new stage_id after inspection.") from error
    if stage["manifest"].get("request_sha256") != hashlib.sha256(canonical_json(ctx["request"])).hexdigest():
        raise ReviewVaultError("conflict", "stage_request_conflict", "The stage_id is already bound to a different apply request.",
                               "Use a new stage_id for a different request.")
    load_review_vault_transaction(stage_path, allow_controlled_test=ctx["request"]["allow_controlled_test"])
    names = [item["path"] for item in stage["manifest"]["outputs"]]
    return _say("complete", "apply_complete", [*names, "stage-manifest.json"], [])


def _make_directories(root: Path, relative_parent: PurePosixPath, created: list[str]) -> None:
    current = root
    for component in relative_parent.parts:
        current = current / component
        if is_link_or_reparse(current):
            raise ReviewVaultError("rejected", "unsafe_reparse_path", "A target parent became a link or reparse point.",
                                   "Remove the unsafe target parent and retry.")
        if current.exists():
            if not current.is_dir():
                raise ReviewVaultError("conflict", "target_parent_conflict", "A target parent exists as a non-directory.",
                                       "Resolve the target parent conflict and retry.")
        else:
            current.mkdir(exist_ok=False)
            created.append(current.relative_to(root).as_posix())
        if not is_within(current.resolve(), root.resolve()):
            raise ReviewVaultError("rejected", "path_outside_review_root", "A target parent resolves outside the review root.",
                                   "Restore the exact review root path and retry.")


def _rollback_created(ctx: dict[str, Any], created_files: list[dict[str, Any]],
                      created_directories: list[str]) -> tuple[list[dict[str, Any]], bool]:
    outcomes: list[dict[str, Any]] = []
    conflicts = False
    for item in reversed(created_files):
        destination = _inside(ctx["review_root"], item["path"])
        if not destination.exists():
            outcomes.append({**item, "action": "removed"})
            continue
        if not destination.is_file() or hash_file(destination) != item["sha256"]:
            conflicts = True
            outcomes.append({**item, "action": "preserved_external"})
            continue
        destination.unlink()
        if destination.exists():
            conflicts = True
            outcomes.append({**item, "action": "preserved_external"})
        else:
            outcomes.append({**item, "action": "removed"})
    for relative in reversed(created_directories):
        directory = _inside(ctx["review_root"], relative)
        if directory.exists() and directory.is_dir():
            try:
                directory.rmdir()
            except OSError:
                conflicts = True
    return outcomes, conflicts


def apply(request: dict[str, Any], request_path: Path) -> int:
    ctx = _load_context("apply", request, request_path)
    existing = _existing_apply_stage(ctx)
    if existing is not None:
        return existing
    if any(item["action"] == "conflict" for item in ctx["files"]):
        status, code = "conflict", "existing_content_conflict"
        next_steps = ["Resolve target conflicts and retry with a new stage_id."]
        transaction_id = str(uuid.uuid4())
        tx = _transaction_manifest(ctx, transaction_id, "conflict", [], [], None, None)
        report = _report(ctx, "apply", status, code, ctx["files"], next_steps, transaction_id=transaction_id)
        files = _commit_apply_result(ctx, report, tx)
        return _say(status, code, files, next_steps)
    try:
        _cli_preflight(ctx)
    except ReviewVaultError as error:
        transaction_id = str(uuid.uuid4())
        tx = _transaction_manifest(ctx, transaction_id, "blocked", [], [], None, None)
        report = _report(ctx, "apply", error.status, error.code, ctx["files"], [error.next_step], transaction_id=transaction_id)
        outputs = _commit_apply_result(ctx, report, tx)
        return _say(error.status, error.code, outputs, [error.next_step])

    transaction_id = str(uuid.uuid4())
    try:
        lock, lock_hash = _acquire_lock(ctx, transaction_id)
    except ReviewVaultError as error:
        tx = _transaction_manifest(ctx, transaction_id, "blocked", [], [], None, None)
        report = _report(ctx, "apply", error.status, error.code, ctx["files"], [error.next_step], transaction_id=transaction_id)
        outputs = _commit_apply_result(ctx, report, tx)
        return _say(error.status, error.code, outputs, [error.next_step])

    journal: Path | None = None
    journal_hash: str | None = None
    created_files: list[dict[str, Any]] = []
    created_directories: list[str] = []
    outcome_files: list[dict[str, Any]] = []
    status, code, next_steps = "complete", "apply_complete", []
    try:
        journal, journal_hash = _new_journal(ctx, transaction_id, ctx["files"])
        for item in ctx["files"]:
            source = _safe_stage_source(Path(item["source_path"]), ctx["bundle_manifest_path"].parent.resolve())
            if hash_file(source) != item["sha256"]:
                raise ReviewVaultError("conflict", "bundle_changed_during_apply", "A staged file changed after plan validation.",
                                       "Regenerate the bundle and retry with a new stage_id.")
            destination = _inside(ctx["review_root"], item["path"])
            current_hash = hash_file(destination) if destination.is_file() else None
            if current_hash != item["before_sha256"]:
                raise ReviewVaultError("conflict", "target_changed_during_apply", "A Vault target changed after the plan snapshot.",
                                       "Review the current target and create a new plan.")
            if current_hash == item["sha256"]:
                outcome_files.append({**item, "action": "same"})
                journal_hash = _append_journal(journal, {"event": "idempotent_target", "path": item["path"], "sha256": item["sha256"]})
                continue
            parent = PurePosixPath(item["path"]).parent
            if parent.parts:
                _make_directories(ctx["review_root"], parent, created_directories)
            destination = _inside(ctx["review_root"], item["path"])
            fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            created = {**item, "action": "created"}
            created_files.append(created)
            journal_hash = _append_journal(journal, {"event": "file_create_started", "path": item["path"], "sha256": item["sha256"]})
            data = source.read_bytes()
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if hash_file(destination) != item["sha256"]:
                raise ReviewVaultError("conflict", "write_hash_mismatch", "A newly written Vault file did not match its staged SHA-256.",
                                       "Inspect the transaction journal and preserve the Vault contents.")
            outcome_files.append(created)
            journal_hash = _append_journal(journal, {"event": "file_created", "path": item["path"], "sha256": item["sha256"]})
        for item in ctx["files"]:
            destination = _inside(ctx["review_root"], item["path"], require_file=True)
            if hash_file(destination) != item["sha256"]:
                raise ReviewVaultError("conflict", "local_readback_mismatch", "A Vault file changed before CLI readback.",
                                       "Inspect the target and retry only after resolving the conflict.")
            if Path(item["path"]).suffix.casefold() in {".md", ".base"}:
                readback = _cli_read(ctx, item["path"])
                if _hash_bytes(readback) != item["sha256"]:
                    raise ReviewVaultError("blocked", "cli_readback_mismatch", "Obsidian CLI readback did not match the staged bytes.",
                                           "Preserve external edits and inspect the CLI readback before retrying.")
                journal_hash = _append_journal(journal, {"event": "cli_readback", "path": item["path"],
                                                          "sha256": _hash_bytes(readback)})
        tx_files = [{"path": item["path"], "source_path": item["source_path"], "sha256": item["sha256"],
                     "before_sha256": item["before_sha256"], "action": "created" if item["action"] == "created" else "same"}
                    for item in outcome_files]
        tx = _transaction_manifest(ctx, transaction_id, "committed", tx_files, created_directories, journal, journal_hash)
        report = _report(ctx, "apply", status, code, outcome_files, next_steps, transaction_id=transaction_id)
        outputs = _commit_apply_result(ctx, report, tx)
        if not _release_lock(lock, lock_hash):
            return _say("blocked", "transaction_lock_release_failed", outputs,
                        ["Inspect the transaction lock before starting another apply operation."])
        return _say(status, code, outputs, next_steps)
    except ReviewVaultError as error:
        status, code, next_steps = error.status, error.code, [error.next_step]
    except (OSError, subprocess.TimeoutExpired) as error:
        status, code, next_steps = "blocked", "transaction_io_failed", ["Inspect the transaction journal and current Vault files before retrying."]
    rollback_outcomes, rollback_conflict = _rollback_created(ctx, created_files, created_directories)
    if rollback_conflict:
        status, code = "conflict", "rollback_external_modification"
        next_steps = ["External or unowned Vault changes were preserved; inspect the immutable transaction journal."]
    if journal is not None:
        try:
            journal_hash = _append_journal(journal, {"event": "conditional_rollback", "paths": [x["path"] for x in rollback_outcomes],
                                                      "conflict": rollback_conflict})
        except OSError:
            status, code = "conflict", "transaction_journal_write_failed"
            next_steps = ["The transaction journal could not be finalized; preserve the lock and inspect it manually."]
    state = "conflict" if status == "conflict" else "rolled_back"
    tx_files = [{"path": item["path"], "source_path": item["source_path"], "sha256": item["sha256"],
                 "before_sha256": item["before_sha256"], "action": "created"}
                for item in created_files]
    tx = _transaction_manifest(ctx, transaction_id, state, tx_files, created_directories, journal, journal_hash)
    report_files = outcome_files + rollback_outcomes
    report = _report(ctx, "apply", status, code, report_files, next_steps, transaction_id=transaction_id)
    outputs = _commit_apply_result(ctx, report, tx)
    if not rollback_conflict:
        _release_lock(lock, lock_hash)
    return _say(status, code, outputs, next_steps)


def load_review_vault_transaction(stage_manifest_path: str | Path, *,
                                  allow_controlled_test: bool = False) -> dict[str, Any]:
    """Validate and load an immutable committed review-Vault apply transaction."""
    stage_path = resolve_local_path(str(stage_manifest_path), require_exists=True)
    stage = validate_workflow_stage(stage_path, expected_stage_type="review_vault_apply",
                                    allow_controlled_test=allow_controlled_test)
    if stage["manifest"].get("stage_type") != "review_vault_apply":
        raise ReviewVaultError("rejected", "transaction_stage_type_mismatch", "The supplied stage is not a committed review Vault apply stage.",
                               "Provide the committed stage-manifest.json from apply.")
    outputs = {item["path"]: item for item in stage["manifest"]["outputs"]}
    transaction_path = stage_path.parent / "transaction-manifest.json"
    record = outputs.get("transaction-manifest.json")
    if record is None or not transaction_path.is_file() or hash_file(transaction_path) != record["sha256"]:
        raise ReviewVaultError("conflict", "transaction_manifest_changed", "The apply transaction manifest is missing or changed.",
                               "Preserve the apply evidence and investigate the changed transaction manifest.")
    transaction = load_json(transaction_path)
    validate_workflow_document(transaction, "review_vault_transaction_manifest")
    if transaction["state"] != "committed":
        raise ReviewVaultError("blocked", "transaction_not_committed", "Only a committed apply transaction can be consumed downstream.",
                               "Inspect the apply stage state and complete or recover it before downstream use.")
    stage_record = stage["manifest"]
    job = stage["job"]
    stage_inputs = {item["role"]: item["path"] for item in stage_record["inputs"]}
    request_path = resolve_local_path(stage_inputs.get("request", ""), require_exists=True)
    apply_request = load_workflow_request(request_path, "review_vault_request")
    if (hashlib.sha256(canonical_json(apply_request)).hexdigest() != stage_record["request_sha256"]
            or apply_request["stage_id"] != stage_record["stage_id"]):
        raise ReviewVaultError("conflict", "transaction_request_changed", "The apply request does not match its committed stage identity.",
                               "Preserve the stage and inspect its request binding.")
    context = _load_context("apply", apply_request, request_path)
    if (not _same_path(Path(transaction["review_vault_root"]), context["review_root"])
            or transaction["target_scope"] != context["scope"].as_posix()
            or transaction["vault_name"] != context["vault_name"]
            or transaction["test_only"] != context["test_only"]):
        raise ReviewVaultError("conflict", "transaction_request_mismatch", "The transaction root, scope, vault, or evidence class does not match its committed request.",
                               "Preserve the stage and inspect the transaction identity.")
    expected_inputs = {item["role"]: item for item in _stage_inputs(context)}
    actual_inputs = {item["role"]: item for item in stage_record["inputs"]}
    if (set(expected_inputs) != set(actual_inputs)
            or any(expected_inputs[key] != actual_inputs[key] for key in expected_inputs)):
        raise ReviewVaultError("conflict", "transaction_stage_inputs_changed", "The apply stage inputs do not match its validated request and current bundle.",
                               "Preserve the stage and regenerate it from the unchanged committed inputs.")
    if (transaction["job_id"] != stage_record["job_id"]
            or transaction["bundle_stage_manifest_path"] != stage_inputs.get("bundle_stage_manifest")):
        raise ReviewVaultError("rejected", "transaction_identity_mismatch", "The transaction does not match the committed apply stage inputs.",
                               "Use the transaction manifest from the matching apply stage.")
    journal_path = resolve_local_path(transaction["journal_path"], require_exists=True)
    if (not is_within(journal_path, job["job_dir"]) or is_link_or_reparse(journal_path)
            or not journal_path.is_file() or hash_file(journal_path) != transaction["journal_sha256"]):
        raise ReviewVaultError("conflict", "transaction_journal_changed", "The immutable apply journal is missing, outside the job, or changed.",
                               "Preserve all transaction evidence and inspect the journal before proceeding.")
    try:
        events = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines() if line]
    except (OSError, ValueError) as error:
        raise ReviewVaultError("conflict", "transaction_journal_invalid", "The immutable apply journal is not valid JSON Lines.",
                               "Preserve all transaction evidence and inspect the journal before proceeding.") from error
    if not events or events[0].get("event") != "transaction_started":
        raise ReviewVaultError("conflict", "transaction_journal_invalid", "The apply journal has no valid transaction start record.",
                               "Preserve all transaction evidence and inspect the journal before proceeding.")
    started = events[0]
    if (started.get("transaction_id") != transaction["transaction_id"]
            or started.get("bundle_stage_manifest_path") != transaction["bundle_stage_manifest_path"]
            or started.get("review_vault_root") != transaction["review_vault_root"]
            or started.get("target_scope") != transaction["target_scope"]):
        raise ReviewVaultError("conflict", "transaction_journal_identity_mismatch", "The journal start record does not match the transaction identity.",
                               "Preserve all transaction evidence and inspect the journal before proceeding.")
    journal_files = {item.get("path"): item for item in started.get("files", []) if isinstance(item, dict)}
    transaction_files = {item["path"]: item for item in transaction["files"]}
    if set(journal_files) != set(transaction_files) or len(journal_files) != len(started.get("files", [])):
        raise ReviewVaultError("conflict", "transaction_journal_files_mismatch", "The transaction file set does not match the immutable journal start record.",
                               "Preserve all transaction evidence and inspect the journal before proceeding.")
    ownership: dict[str, str] = {}
    started_paths: set[str] = set()
    for event in events[1:]:
        event_name = event.get("event")
        path = event.get("path")
        if event_name == "file_create_started":
            if path in started_paths or path in ownership or path not in journal_files or event.get("sha256") != journal_files[path].get("sha256"):
                raise ReviewVaultError("conflict", "transaction_journal_ownership_mismatch", "Journal file ownership events are duplicated or inconsistent.",
                                       "Preserve all transaction evidence and inspect the journal before proceeding.")
            started_paths.add(path)
        elif event_name in {"file_created", "idempotent_target"}:
            action = "created" if event_name == "file_created" else "same"
            if (path in ownership or path not in journal_files or event.get("sha256") != journal_files[path].get("sha256")
                    or (action == "created" and path not in started_paths)
                    or (action == "same" and path in started_paths)):
                raise ReviewVaultError("conflict", "transaction_journal_ownership_mismatch", "Journal file ownership events are duplicated or inconsistent.",
                                       "Preserve all transaction evidence and inspect the journal before proceeding.")
            started_paths.discard(path)
            ownership[path] = action
        elif event_name == "cli_readback":
            if path not in journal_files or event.get("sha256") != journal_files[path].get("sha256"):
                raise ReviewVaultError("conflict", "transaction_journal_readback_mismatch", "Journal CLI readback evidence does not match the transaction file set.",
                                       "Preserve all transaction evidence and inspect the journal before proceeding.")
        else:
            raise ReviewVaultError("conflict", "transaction_journal_invalid", "The committed transaction journal contains an unsupported event.",
                                   "Preserve all transaction evidence and inspect the journal before proceeding.")
    if started_paths:
        raise ReviewVaultError("conflict", "transaction_journal_incomplete", "The journal contains unfinished file creation events.",
                               "Preserve all transaction evidence and inspect the journal before proceeding.")
    for path, item in transaction_files.items():
        journal_item = journal_files[path]
        if (item["action"] != ownership.get(path) or item["sha256"] != journal_item.get("sha256")
                or item["before_sha256"] != journal_item.get("before_sha256")):
            raise ReviewVaultError("conflict", "transaction_journal_ownership_mismatch", "Transaction ownership does not match immutable journal file events.",
                                   "Preserve all transaction evidence and inspect the journal before proceeding.")
        expected = next((value for value in context["files"] if value["path"] == path), None)
        if expected is None or item["source_path"] != expected["source_path"] or item["sha256"] != expected["sha256"]:
            raise ReviewVaultError("conflict", "transaction_bundle_files_mismatch", "Transaction file identity does not match the current committed bundle.",
                                   "Preserve the stage and regenerate from the unchanged bundle.")
    if set(ownership) != set(transaction_files):
        raise ReviewVaultError("conflict", "transaction_journal_ownership_mismatch", "The journal does not prove ownership for every transaction file.",
                               "Preserve all transaction evidence and inspect the journal before proceeding.")
    report_path = stage_path.parent / "apply-report.json"
    apply_report = load_json(report_path)
    validate_workflow_document(apply_report, "review_vault_report")
    if (apply_report.get("transaction_id") != transaction["transaction_id"]
            or apply_report.get("review_vault_root") != transaction["review_vault_root"]
            or apply_report.get("target_scope") != transaction["target_scope"]
            or apply_report.get("bundle_stage_manifest_path") != transaction["bundle_stage_manifest_path"]):
        raise ReviewVaultError("conflict", "transaction_report_mismatch", "The apply report is not bound to this transaction.",
                               "Preserve the stage and inspect the apply evidence.")
    return {"stage": stage, "transaction": transaction, "transaction_path": transaction_path,
            "journal_path": journal_path, "test_only": transaction["test_only"]}


def _load_transaction(ctx: dict[str, Any]) -> tuple[dict[str, Any], Path]:
    loaded = load_review_vault_transaction(ctx["request"]["transaction_stage_manifest_path"],
        allow_controlled_test=ctx["request"]["allow_controlled_test"])
    transaction = loaded["transaction"]
    transaction_path = loaded["transaction_path"]
    if transaction["job_id"] != ctx["job_manifest"]["job_id"] or transaction["bundle_stage_manifest_path"] != str(ctx["bundle_manifest_path"]):
        raise ReviewVaultError("rejected", "transaction_identity_mismatch", "The transaction belongs to a different job or audit bundle.",
                               "Use the apply transaction created for this exact job and bundle.")
    if not _same_path(Path(transaction["review_vault_root"]), ctx["review_root"]) or transaction["target_scope"] != ctx["scope"].as_posix():
        raise ReviewVaultError("rejected", "transaction_target_mismatch", "The transaction is bound to a different review root or target scope.",
                               "Use the exact review Vault and target scope recorded by apply.")
    return transaction, transaction_path


def verify(request: dict[str, Any], request_path: Path) -> int:
    ctx = _load_context("verify", request, request_path)
    existing = _existing_verify_stage(ctx)
    if existing is not None:
        return existing
    transaction, transaction_path = _load_transaction(ctx)
    if transaction["state"] != "committed":
        raise ReviewVaultError("blocked", "transaction_not_committed", "Only a committed apply transaction can be verified.",
                               "Complete or recover the apply transaction before verification.")
    _cli_preflight(ctx)
    outcomes: list[dict[str, Any]] = []
    status, code = "complete", "verify_complete"
    next_steps: list[str] = []
    for item in transaction["files"]:
        destination = _inside(ctx["review_root"], item["path"], require_file=True)
        current_hash = hash_file(destination)
        if current_hash != item["sha256"]:
            status, code = "conflict", "vault_content_changed"
            outcomes.append({**item, "action": "conflict"})
        else:
            if Path(item["path"]).suffix.casefold() in {".md", ".base"}:
                readback = _cli_read(ctx, item["path"])
                if _hash_bytes(readback) != item["sha256"]:
                    status, code = "conflict", "cli_readback_mismatch"
                    outcomes.append({**item, "action": "conflict"})
                    continue
            outcomes.append({**item, "action": "verified"})
    materials: list[dict[str, Any]] = []
    for relative in request.get("decision_relative_paths", []):
        rel = _safe_relative(relative)
        path = _inside(ctx["review_root"], ctx["scope"] / rel, require_file=True)
        before = hash_file(path)
        readback = _cli_read(ctx, (ctx["scope"] / rel).as_posix())
        after = hash_file(path)
        if before != after or _hash_bytes(readback) != before:
            status, code = "conflict", "user_material_readback_mismatch"
            continue
        materials.append({"path": str(path), "review_vault_root": str(ctx["review_root"]),
            "relative_path": (ctx["scope"] / rel).as_posix(), "file_sha256": before, "readback_sha256": _hash_bytes(readback),
            "cli_identity": {"executable": ctx["executable"], "vault_name": ctx["vault_name"], "vault_root": str(ctx["review_root"])},
            "transaction_id": transaction["transaction_id"], "bundle_identity_sha256": hash_file(ctx["bundle_manifest_path"]),
            "observed_at": datetime.now(timezone.utc).isoformat(), "evidence_kind": "test_only" if ctx["test_only"] else "actual"})
    if status != "complete":
        next_steps = ["Inspect current Vault bytes and CLI readback; do not overwrite externally changed files."]
    report = _report(ctx, "verify", status, code, outcomes, next_steps, transaction_id=transaction["transaction_id"],
                     transaction_stage_manifest_path=str(resolve_local_path(request["transaction_stage_manifest_path"], require_exists=True)),
                     user_materials=materials)
    outputs = _commit_report(ctx, "verify", report, extra_inputs={"transaction_manifest": transaction_path})
    return _say(status, code, outputs, next_steps)


def _existing_verify_stage(ctx: dict[str, Any]) -> int | None:
    stage_dir = resolve_workflow_stage_directory(ctx["job"], ctx["request"]["stage_id"])
    if not stage_dir.exists():
        return None
    if is_link_or_reparse(stage_dir) or not stage_dir.is_dir() or not is_within(stage_dir.resolve(), ctx["job_dir"]):
        raise ReviewVaultError("conflict", "stage_incomplete", "The requested verify stage path exists but is unsafe or incomplete.",
                               "Preserve the stage directory and use a new stage_id after inspection.")
    stage_path = stage_dir / "stage-manifest.json"
    if not stage_path.is_file() or is_link_or_reparse(stage_path):
        raise ReviewVaultError("conflict", "stage_incomplete", "The requested verify stage has no valid committed manifest.",
                               "Preserve the partial stage and use a new stage_id after inspection.")
    try:
        stage = validate_workflow_stage(stage_path, expected_stage_type="review_vault_verify",
            allow_controlled_test=ctx["request"]["allow_controlled_test"])
    except WorkflowError as error:
        raise ReviewVaultError("conflict", "stage_incomplete", "The existing verify stage is not a valid committed stage.",
                               "Preserve the stage and use a new stage_id after inspection.") from error
    expected_hash = hashlib.sha256(canonical_json(ctx["request"])).hexdigest()
    if stage["manifest"].get("request_sha256") != expected_hash:
        raise ReviewVaultError("conflict", "stage_request_conflict", "The stage_id is already bound to a different verify request.",
                               "Use a new stage_id for a different request.")
    try:
        loaded = load_review_vault_verify_stage(stage_path,
            allow_controlled_test=ctx["request"]["allow_controlled_test"])
    except WorkflowError as error:
        raise ReviewVaultError("conflict", "stage_incomplete", "The existing verify stage cannot be safely replayed.",
                               "Preserve the stage and create a new stage_id after inspection.") from error
    names = [item["path"] for item in stage["manifest"]["outputs"]]
    report = loaded["report"]
    return _say(report["status"], report["code"], [*names, "stage-manifest.json"], report["next_steps"])


def load_review_vault_verify_stage(stage_manifest_path: str | Path, *,
                                   allow_controlled_test: bool = False) -> dict[str, Any]:
    """Validate a verify stage and recheck current bytes for every recorded user material."""
    stage_path = resolve_local_path(str(stage_manifest_path), require_exists=True)
    stage = validate_workflow_stage(stage_path, expected_stage_type="review_vault_verify",
                                    allow_controlled_test=allow_controlled_test)
    record = stage["manifest"]
    inputs = {item["role"]: item for item in record["inputs"]}
    request_path = resolve_local_path(inputs["request"]["path"], require_exists=True)
    request = load_workflow_request(request_path, "review_vault_request")
    if (hashlib.sha256(canonical_json(request)).hexdigest() != record["request_sha256"]
            or request["stage_id"] != record["stage_id"] or not request.get("transaction_stage_manifest_path")):
        raise ReviewVaultError("conflict", "verify_request_binding_mismatch", "The verify request does not match its immutable stage binding.",
                               "Preserve the verify evidence and inspect its request stage.")
    context = _load_context("verify", request, request_path)
    bundle_path = resolve_local_path(inputs["bundle_stage_manifest"]["path"], require_exists=True)
    transaction_stage_path = resolve_local_path(request["transaction_stage_manifest_path"], require_exists=True)
    transaction = load_review_vault_transaction(transaction_stage_path, allow_controlled_test=allow_controlled_test)
    transaction_value = transaction["transaction"]
    expected_inputs = {"request", "job_manifest", "bundle_stage_manifest", "job_policy", "transaction_manifest"}
    if set(inputs) != expected_inputs or inputs["transaction_manifest"]["path"] != str(transaction["transaction_path"]):
        raise ReviewVaultError("conflict", "verify_inputs_mismatch", "The verify stage inputs do not match the bound apply transaction.",
                               "Preserve the verify evidence and inspect its stage inputs.")
    expected_stage_inputs = {item["role"]: item for item in _stage_inputs(
        context, {"transaction_manifest": transaction["transaction_path"]})}
    if any(expected_stage_inputs.get(role) != item for role, item in inputs.items()):
        raise ReviewVaultError("conflict", "verify_input_hash_mismatch", "A verify stage input no longer matches its committed request or transaction.",
                               "Preserve the stage and inspect its recorded input hashes.")
    outputs = {item["path"]: item for item in record["outputs"]}
    report_path = stage_path.parent / "verify-report.json"
    if "verify-report.json" not in outputs or not report_path.is_file() or hash_file(report_path) != outputs["verify-report.json"]["sha256"]:
        raise ReviewVaultError("conflict", "verify_report_changed", "The committed verify report is missing or changed.",
                               "Preserve the stage and inspect the report hash.")
    report = load_json(report_path)
    validate_workflow_document(report, "review_vault_report")
    if report["status"] != "complete":
        raise ReviewVaultError("blocked", "verify_stage_not_complete", "Only a complete verify report can provide downstream user-material evidence.",
                               "Resolve verify conflicts and create a new complete verify stage.")
    expected_root = transaction_value["review_vault_root"]
    expected_bundle_hash = hash_file(bundle_path)
    expected_provenance = {"input_kind": context["bundle"]["input_kind"],
                           "execution_kind": context["bundle"]["execution_kind"]}
    if (report["test_only"] != transaction["test_only"] or report["test_only"] != context["test_only"]
            or transaction_value["provenance"] != expected_provenance):
        raise ReviewVaultError("conflict", "verify_evidence_class_mismatch", "The verify report or apply transaction evidence class does not match validated bundle provenance.",
                               "Preserve the evidence and regenerate it through the validated workflow.")
    if (report["command"] != "verify" or report["job_id"] != record["job_id"]
            or report["stage_id"] != record["stage_id"] or report["review_vault_root"] != expected_root
            or report["target_scope"] != transaction_value["target_scope"]
            or report["bundle_stage_manifest_path"] != str(bundle_path)
            or report.get("transaction_id") != transaction_value["transaction_id"]
            or resolve_local_path(report["transaction_stage_manifest_path"], require_exists=True) != transaction_stage_path):
        raise ReviewVaultError("conflict", "verify_transaction_binding_mismatch", "The verify report is not bound to this job, bundle, root, scope, and apply transaction.",
                               "Preserve the verify evidence and inspect its transaction binding.")
    tx_files = {item["path"]: item for item in transaction_value["files"]}
    report_files = {item["path"]: item for item in report["files"]}
    if len(report_files) != len(report["files"]) or set(report_files) != set(tx_files):
        raise ReviewVaultError("conflict", "verify_file_set_mismatch", "The verify report does not cover exactly the committed transaction file set.",
                               "Re-run verify and preserve a complete file report.")
    for path, tx_item in tx_files.items():
        reported = report_files[path]
        current = _inside(Path(expected_root), path, require_file=True)
        if (reported["action"] != "verified" or reported["source_path"] != tx_item["source_path"]
                or reported["sha256"] != tx_item["sha256"] or reported["before_sha256"] != tx_item["before_sha256"]
                or hash_file(current) != tx_item["sha256"]):
            raise ReviewVaultError("conflict", "verify_file_bytes_mismatch", "A verified Vault file report or current file bytes differ from the committed transaction.",
                                   "Re-run verify after resolving changed package bytes.")
    materials = report["user_materials"]
    requested_paths = {(context["scope"] / _safe_relative(value)).as_posix()
                       for value in request.get("decision_relative_paths", [])}
    proof_paths = [material.get("relative_path") for material in materials]
    if len(proof_paths) != len(set(proof_paths)) or set(proof_paths) != requested_paths:
        raise ReviewVaultError("conflict", "verify_material_set_mismatch", "Verify user-material evidence does not exactly match the requested decision paths.",
                               "Re-run verify with one proof for every requested material and no extra paths.")
    for material in materials:
        if (material["review_vault_root"] != expected_root
                or material["transaction_id"] != transaction_value["transaction_id"]
                or material["bundle_identity_sha256"] != expected_bundle_hash
                or material["evidence_kind"] != ("test_only" if transaction["test_only"] else "actual")):
            raise ReviewVaultError("conflict", "verify_material_identity_mismatch", "User-material evidence identity does not match the apply transaction.",
                                   "Preserve the evidence and inspect its bundle and transaction identity.")
        relative = _safe_relative(material["relative_path"])
        if not relative.is_relative_to(_safe_relative(transaction_value["target_scope"])):
            raise ReviewVaultError("rejected", "verify_material_outside_scope", "A user-material proof is outside the transaction target scope.",
                                   "Re-run verify with materials contained by the exact target scope.")
        absolute = _inside(Path(expected_root), relative, require_file=True)
        if (str(absolute) != material["path"] or hash_file(absolute) != material["file_sha256"]
                or material["file_sha256"] != material["readback_sha256"]):
            raise ReviewVaultError("conflict", "verify_material_bytes_changed", "A user-material file changed after CLI readback or no longer matches its proof.",
                                   "Re-run verify against current bytes before consuming this evidence.")
        cli = material["cli_identity"]
        if (cli["vault_root"] != expected_root or cli["vault_name"] != transaction_value["vault_name"]
                or cli["executable"] != request.get("obsidian_executable", "obsidian")):
            raise ReviewVaultError("conflict", "verify_cli_identity_mismatch", "User-material proof names a different CLI or Vault identity.",
                                   "Preserve the evidence and inspect its CLI identity fields.")
    return {"stage": stage, "report": report, "transaction": transaction,
            "user_materials": materials, "test_only": transaction["test_only"]}


def rollback(request: dict[str, Any], request_path: Path) -> int:
    ctx = _load_context("rollback", request, request_path)
    transaction, transaction_path = _load_transaction(ctx)
    if transaction["state"] != "committed":
        raise ReviewVaultError("blocked", "transaction_not_committed", "Only a committed apply transaction can be rolled back.",
                               "Inspect the existing transaction state before retrying.")
    try:
        _cli_preflight(ctx)
    except ReviewVaultError as error:
        report = _report(ctx, "rollback", error.status, error.code, [], [error.next_step],
                         transaction_id=transaction["transaction_id"])
        outputs = _commit_report(ctx, "rollback", report, extra_inputs={"transaction_manifest": transaction_path})
        return _say(error.status, error.code, outputs, [error.next_step])
    lock, lock_hash = _acquire_lock(ctx, transaction["transaction_id"] + "-rollback")
    outcomes: list[dict[str, Any]] = []
    conflict = False
    for item in reversed(transaction["files"]):
        destination = _inside(ctx["review_root"], item["path"])
        if item["action"] != "created":
            outcomes.append({**item, "action": "preserved_external"})
        elif not destination.exists():
            outcomes.append({**item, "action": "removed"})
        elif destination.is_file() and hash_file(destination) == item["sha256"]:
            destination.unlink()
            outcomes.append({**item, "action": "removed"})
        else:
            conflict = True
            outcomes.append({**item, "action": "preserved_external"})
    status, code = ("conflict", "rollback_external_modification") if conflict else ("complete", "rollback_complete")
    next_steps = ["Externally changed or pre-existing files were preserved; inspect conflicts."] if conflict else []
    report = _report(ctx, "rollback", status, code, outcomes, next_steps,
                     transaction_id=transaction["transaction_id"],
                     transaction_stage_manifest_path=str(resolve_local_path(request["transaction_stage_manifest_path"], require_exists=True)))
    outputs = _commit_report(ctx, "rollback", report, extra_inputs={"transaction_manifest": transaction_path})
    if not conflict:
        _release_lock(lock, lock_hash)
    return _say(status, code, outputs, next_steps)


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "apply", "verify", "rollback"):
        command = commands.add_parser(name)
        command.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        request_path = args.request.expanduser()
        if not request_path.is_absolute():
            request_path = Path.cwd() / request_path
        request_path = resolve_local_path(str(request_path), require_exists=True)
        request = load_workflow_request(request_path, "review_vault_request")
        if args.command == "plan":
            return plan(request, request_path)
        if args.command == "apply":
            return apply(request, request_path)
        if args.command == "verify":
            return verify(request, request_path)
        if args.command == "rollback":
            return rollback(request, request_path)
        return _say("rejected", "operation_not_implemented", [],
                    ["Use plan until the requested transaction operation is available."])
    except ReviewVaultError as error:
        return _say(error.status, error.code, [], [error.next_step])
    except WorkflowError as error:
        if error.code in {"quality_paused", "control_chain_invalid", "control_chain_unsupported"}:
            return _say("blocked", error.code, [], ["Resolve the quality-control gate and retry with a new stage_id."])
        if error.code in {"stage_conflict", "stage_input_changed", "stale", "stage_registration_mismatch"}:
            return _say("conflict", error.code, [], ["Preserve the existing stage and revalidate its current inputs before retrying."])
        return _say("rejected", error.code, [], ["Correct the request fields and retry."])
    except ContractError as error:
        return _say("rejected", error.code, [], ["Correct the request paths and fields, then retry."])
    except (OSError, ValueError):
        return _say("rejected", "invalid_request", [], ["Correct the request paths and fields, then retry."])


if __name__ == "__main__":
    raise SystemExit(main())
