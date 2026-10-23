"""Export and import one traceable translation task through the public CLI."""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from job_contract import canonical_json, hash_file, load_json, resolve_local_path
from json_io import configure_utf8_output
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_current_quality_chain,
    validate_workflow_document, validate_workflow_job, validate_workflow_stage)


def _response(status: str, code: str, output_files: list[str] | None = None, message: str | None = None) -> int:
    exit_code = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}[status]
    print(json.dumps({"status": status, "code": code, "output_files": output_files or [],
                      "next_steps": [] if status == "complete" else [message or "Inspect evidence and retry with a new stage_id."]}, ensure_ascii=False, sort_keys=True))
    return exit_code


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _export(request_path: Path) -> int:
    request = load_workflow_request(request_path, "workflow_export_request")
    job = validate_workflow_job(Path(request["manifest_path"]))
    quality = validate_current_quality_chain(Path(request["manifest_path"]), Path(request["source_advance_manifest_path"]),
        Path(request["candidate_stage_manifest_path"]), request["block_ids"], allow_controlled_test=request["allow_controlled_test"])
    if request["task_kind"] != "translation" or len(request["block_ids"]) != 1:
        raise WorkflowError("translation_scope_invalid", "A translation task must export exactly one primary source block.")
    blocks = quality["blocks"]
    by_id = {block["block_id"]: block for block in quality["candidate"]["blocks"]}
    contexts: list[dict[str, Any]] = []
    for block_id in request["context_block_ids"]:
        block = by_id.get(block_id)
        if block is None or block_id in request["block_ids"]:
            raise WorkflowError("context_block_invalid", "Context blocks must be explicit distinct blocks in the same candidate stage.")
        contexts.append(block)
    if len(contexts) != len(request["context_block_ids"]):
        raise WorkflowError("context_block_invalid", "Context block identities must be unique.")
    for block in blocks:
        if block.get("source", {}).get("sha256") != quality["job"]["manifest"].get("source_sha256"):
            raise WorkflowError("source_identity_mismatch", "A translation block does not bind the registered source hash.")
    input_digest = _sha(canonical_json({"blocks": blocks, "context_blocks": contexts,
        "dependencies": quality["dependency_hashes"], "job_id": job["manifest"]["job_id"],
        "input_identity": job["manifest"]["input_identity"], "source_sha256": job["manifest"]["source_sha256"]}))
    task: dict[str, Any] = {"schema_version": "1.0", "task_id": request["task_id"], "task_kind": "translation",
        "prompt_version": "translation-1.0", "job_id": job["manifest"]["job_id"], "input_identity": job["manifest"]["input_identity"],
        "standard_id": job["manifest"]["standard_id"], "edition": job["manifest"]["edition"], "source_sha256": job["manifest"]["source_sha256"],
        "block_ids": request["block_ids"], "blocks": blocks, "context_blocks": contexts, "dependencies": quality["dependency_hashes"],
        "expected_producer": request["expected_producer"], "input_sha256": input_digest, "input_kind": quality["input_kind"],
        "execution_kind": quality["execution_kind"], "test_only": quality["test_only"],
        "manifest_path": str(job["manifest_path"]), "source_advance_manifest_path": str(quality["advance_manifest_path"]),
        "candidate_stage_manifest_path": str(quality["candidate_manifest_path"]), "allow_controlled_test": request["allow_controlled_test"]}
    task["request_sha256"] = _sha(canonical_json({key: value for key, value in task.items() if key not in {"request_sha256", "manifest_path", "source_advance_manifest_path", "candidate_stage_manifest_path", "allow_controlled_test"}}))
    validate_workflow_document(task, "workflow_task")
    stage_dir = resolve_workflow_stage_directory(job, request["stage_id"])
    task_bytes = canonical_json(task)
    md = "# Translation task\n\n" + f"Task: {task['task_id']}\n\n" + "Translate the source block below. Return a translation for its exact block_id; preserve technical meaning and source references.\n\n" + "```json\n" + task_bytes.decode("utf-8") + "```\n"
    status = {"schema_version": "1.0", "task_id": task["task_id"], "task_kind": "translation", "status": "waiting_model",
        "human_reviewed": False, "execution_evidence_status": "not_observed", "test_only": quality["test_only"]}
    output_bytes = {"task.json": task_bytes, "task.md": md.encode("utf-8"), "task-status.json": canonical_json(status)}
    inputs = [{"role": role, "path": path, "sha256": digest} for role, path, digest in [
        ("source_advance_manifest", str(quality["advance_manifest_path"]), hash_file(quality["advance_manifest_path"])),
        ("candidate_stage_manifest", str(quality["candidate_manifest_path"]), hash_file(quality["candidate_manifest_path"]))]]
    outputs = [{"path": name, "sha256": _sha(contents)} for name, contents in sorted(output_bytes.items())]
    record = build_workflow_stage_record(job=job, stage_id=request["stage_id"], stage_type="task_export", request=request, inputs=inputs, outputs=outputs)
    created = commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=output_bytes)
    return _response("complete", "exported" if created else "idempotent", [*output_bytes, "stage-manifest.json"])


def _check_trace(task: dict[str, Any], result: dict[str, Any], task_stage: dict[str, Any]) -> bool:
    refs = result.get("evidence_refs")
    if not isinstance(refs, list) or not refs:
        return False
    if len(refs) != 1:
        raise WorkflowError("trace_invalid", "Exactly one fixed-shape trace reference is required.")
    ref = refs[0]
    if set(ref) != {"kind", "path", "sha256"} or ref.get("kind") != "codex_task_trace":
        raise WorkflowError("trace_invalid", "Execution evidence must use a local codex_task_trace reference.")
    trace_path = resolve_local_path(ref["path"], require_exists=True)
    if not trace_path.is_file() or hash_file(trace_path) != ref["sha256"]:
        raise WorkflowError("trace_invalid", "Execution trace file is missing or its byte hash changed.")
    trace = load_workflow_request(trace_path, "workflow_trace")
    expected_content_hash = _sha(canonical_json(result["result"]))
    for key, expected in (("task_id", task["task_id"]), ("task_kind", "translation"),
        ("request_sha256", task["request_sha256"]), ("result_content_sha256", expected_content_hash),
        ("model", task["expected_producer"]["model"]), ("effort", task["expected_producer"]["effort"])):
        if trace.get(key) != expected:
            raise WorkflowError("trace_mismatch", "Execution trace does not match exported task and imported result.")
    if result.get("request_sha256") != task.get("request_sha256") or result.get("input_sha256") != task.get("input_sha256"):
        raise WorkflowError("result_task_mismatch", "Result request or input hash differs from the exported task.")
    producer = result["producer"]
    if producer["model"] != trace["model"] or producer["effort"] != trace["effort"] or producer["task_ref"] != trace["task_ref"]:
        raise WorkflowError("producer_mismatch", "Result producer differs from its bound execution trace.")
    if producer["execution_kind"] == "controlled_test" and trace["evidence_kind"] != "test_only":
        raise WorkflowError("evidence_kind_mismatch", "Controlled task traces must remain test_only.")
    if producer["execution_kind"] == "codex_task" and trace["evidence_kind"] != "actual":
        raise WorkflowError("evidence_kind_mismatch", "A real task trace must carry actual evidence_kind.")
    raw = trace["raw_record"]
    raw_path = resolve_local_path(raw["path"], require_exists=True)
    if not raw_path.is_file() or hash_file(raw_path) != raw["sha256"]:
        raise WorkflowError("trace_record_missing", "Execution trace does not bind a readable original task record.")
    raw_value = load_json(raw_path)
    if raw_value.get("task_ref") != trace["task_ref"] or raw_value.get("turn_or_call_id") != trace["turn_or_call_id"]:
        raise WorkflowError("trace_record_mismatch", "Bound original record does not match the trace task reference and call id.")
    if trace["capture_method"] == "user_export" and raw_value.get("user_confirmed") is not True:
        raise WorkflowError("user_export_unconfirmed", "A user-exported record requires explicit confirmation in the bound record.")
    return True


def _import(request_path: Path) -> int:
    request = load_workflow_request(request_path, "workflow_import_request")
    job = validate_workflow_job(Path(request["manifest_path"]))
    stage_validation = validate_workflow_stage(Path(request["task_stage_manifest_path"]), expected_stage_type="task_export",
        allow_controlled_test=request["allow_controlled_test"])
    task = load_json(stage_validation["output_paths"]["task.json"])
    if task.get("manifest_path") != str(job["manifest_path"]) or task.get("task_kind") != "translation":
        raise WorkflowError("task_job_mismatch", "Exported task is not bound to the requested job or translation kind.")
    quality = validate_current_quality_chain(Path(task["manifest_path"]), Path(task["source_advance_manifest_path"]),
        Path(task["candidate_stage_manifest_path"]), task["block_ids"], allow_controlled_test=request["allow_controlled_test"])
    if quality["dependency_hashes"] != task["dependencies"] or quality["blocks"] != task["blocks"]:
        raise WorkflowError("stale_task", "Source, upstream stage or task scope changed after export; export a new task.")
    result_path = resolve_local_path(request["result_path"], require_exists=True)
    result = load_workflow_request(result_path, "workflow_result")
    if result["task_id"] != task["task_id"] or result["task_kind"] != task["task_kind"]:
        raise WorkflowError("result_task_mismatch", "Result does not identify the exported translation task.")
    if result["producer"]["model"] != task["expected_producer"]["model"] or result["producer"]["effort"] != task["expected_producer"]["effort"]:
        raise WorkflowError("producer_mismatch", "Result model and effort do not match the expected producer.")
    if not isinstance(result["result"].get("translation"), str) or not result["result"]["translation"].strip() or result["result"].get("block_id") != task["block_ids"][0]:
        raise WorkflowError("translation_result_invalid", "Translation result must identify the exact source block and contain non-empty text.")
    if not _check_trace(task, result, stage_validation):
        return _response("blocked", "waiting_model", message="No bound task execution trace is available; keep the task waiting_model.")
    task_block = task["blocks"][0]
    translation = {"schema_version": "1.0", "job_id": task["job_id"], "input_identity": task["input_identity"],
        "standard_id": task["standard_id"], "edition": task["edition"], "source_sha256": task["source_sha256"],
        "block_id": task_block["block_id"], "original_text": task_block["original_text"], "translation": result["result"]["translation"],
        "source": task_block["source"], "task_id": task["task_id"], "attempt_id": request["attempt_id"],
        "task_ref": result["producer"]["task_ref"], "producer": result["producer"], "human_reviewed": False}
    report = {"schema_version": "1.0", "task_id": task["task_id"], "attempt_id": request["attempt_id"],
        "status": "imported", "execution_evidence_status": "record_bound_not_authenticated",
        "evidence_kind": "test_only" if result["producer"]["execution_kind"] == "controlled_test" else "actual",
        "test_only": bool(task["test_only"] or result["producer"]["execution_kind"] == "controlled_test"), "human_reviewed": False}
    result_doc = {"schema_version": "1.0", "task_id": task["task_id"], "attempt_id": request["attempt_id"],
        "result": result, "trace_refs": result["evidence_refs"]}
    attempt_dir = resolve_workflow_stage_directory(job, request["stage_id"])
    # Attempts are immutable: the task_id has at most one committed import.
    for sibling in (job["job_dir"] / "workflow-stages").glob("*/result.json"):
        prior = load_json(sibling)
        if prior.get("task_id") == task["task_id"]:
            if prior.get("attempt_id") == request["attempt_id"] and prior == result_doc:
                return _response("complete", "idempotent", ["result.json", "import-report.json", "translation-draft.json", "stage-manifest.json"])
            raise WorkflowError("attempt_conflict", "This task already has an import; export a new task for another attempt.")
    output_bytes = {"result.json": canonical_json(result_doc), "import-report.json": canonical_json(report),
                    "translation-draft.json": canonical_json(translation)}
    inputs = [{"role": "task_stage_manifest", "path": str(Path(request["task_stage_manifest_path"]).resolve()), "sha256": hash_file(Path(request["task_stage_manifest_path"]))},
        {"role": "result", "path": str(result_path), "sha256": hash_file(result_path)}]
    for ref in result["evidence_refs"]:
        inputs.append({"role": "trace", "path": str(resolve_local_path(ref["path"], require_exists=True)), "sha256": ref["sha256"]})
    outputs = [{"path": name, "sha256": _sha(contents)} for name, contents in sorted(output_bytes.items())]
    record = build_workflow_stage_record(job=job, stage_id=request["stage_id"], stage_type="task_import", request=request, inputs=inputs, outputs=outputs)
    created = commit_workflow_stage(stage_dir=attempt_dir, record=record, output_bytes=output_bytes)
    return _response("complete", "imported" if created else "idempotent", [*output_bytes, "stage-manifest.json"])


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description="Export and import one source-bound translation task.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "import"):
        command = sub.add_parser(name)
        command.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        request_path = resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd() / args.request), require_exists=True)
        return _export(request_path) if args.command == "export" else _import(request_path)
    except WorkflowError as error:
        if error.code in {"stage_conflict", "stage_input_changed", "stale_task", "attempt_conflict", "trace_mismatch"}:
            return _response("conflict", error.code, message=str(error))
        if error.code in {"block_not_ready", "controlled_test_forbidden", "control_chain_invalid", "control_chain_unsupported", "trace_record_missing", "source_evidence_unknown"}:
            return _response("blocked", error.code, message=str(error))
        return _response("rejected", error.code, message=str(error))
    except (OSError, ValueError, KeyError, TypeError):
        return _response("rejected", "filesystem_or_manifest_error")


if __name__ == "__main__":
    raise SystemExit(main())
