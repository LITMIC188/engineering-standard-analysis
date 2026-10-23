"""Shared integrity and stage boundaries for workflow task CLIs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, is_link_or_reparse, is_within, load_json, resolve_local_path, validate_job_manifest


class WorkflowError(ContractError):
    """A workflow request, evidence chain, or committed stage is invalid."""


def load_workflow_request(path: Path, schema_name: str) -> dict[str, Any]:
    value = load_json(path)
    schema_path = Path(__file__).resolve().parents[1] / "schemas" / f"{schema_name}.schema.json"
    schema = load_json(schema_path)
    try:
        import jsonschema

        jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(value)
    except ImportError as error:
        raise WorkflowError("schema_validator_unavailable", "The configured JSON Schema validator is unavailable.") from error
    except Exception as error:
        if error.__class__.__module__.startswith("jsonschema"):
            raise WorkflowError("invalid_request_schema", "The request does not match its declared schema.") from error
        raise
    return value


def validate_workflow_document(value: dict[str, Any], schema_name: str) -> None:
    schema = load_json(Path(__file__).resolve().parents[1] / "schemas" / f"{schema_name}.schema.json")
    try:
        import jsonschema
        jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(value)
    except Exception as error:
        raise WorkflowError("invalid_document_schema", f"Workflow document does not match {schema_name} schema 1.0.") from error


def validate_workflow_job(manifest_path: Path) -> dict[str, Any]:
    path = resolve_local_path(str(manifest_path), require_exists=True)
    registration = validate_job_manifest(path)
    return {"registration": registration, "manifest": registration["manifest"], "manifest_path": path,
            "job_dir": path.parent, "policy": registration.get("policy")}


def resolve_workflow_stage_directory(job: dict[str, Any], stage_id: str) -> Path:
    if not isinstance(stage_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", stage_id) or stage_id.endswith((".", " ")):
        raise WorkflowError("invalid_stage_id", "stage_id must be a safe path component.")
    if stage_id.split(".", 1)[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
        raise WorkflowError("invalid_stage_id", "stage_id cannot be a reserved Windows device name.")
    root = Path(job["job_dir"]) / "workflow-stages"
    target = root / stage_id
    if not is_within(target, Path(job["job_dir"])) or any(is_link_or_reparse(item) for item in (root, target)):
        raise WorkflowError("unsafe_stage_path", "Workflow stages must remain in the registered job and cannot use links.")
    if root.exists() and not root.is_dir():
        raise WorkflowError("unsafe_stage_path", "workflow-stages must be a directory.")
    return target


def workflow_stage_sha256(record: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json({key: value for key, value in record.items() if key != "manifest_sha256"})).hexdigest()


def _registry() -> dict[str, list[str]]:
    value = load_json(Path(__file__).resolve().parents[1] / "schemas" / "workflow_stage_registry.json")
    registry = value.get("workflow_stages")
    if not isinstance(registry, dict) or not registry:
        raise WorkflowError("stage_registry_invalid", "Workflow stage registry must declare concrete required outputs.")
    for name, outputs in registry.items():
        if not isinstance(name, str) or not isinstance(outputs, list) or not outputs or any(not isinstance(path, str) or Path(path).is_absolute() or ".." in Path(path).parts for path in outputs):
            raise WorkflowError("stage_registry_invalid", "Workflow stage registry contains an invalid type or output path.")
    return registry


def build_workflow_stage_record(*, job: dict[str, Any], stage_id: str, stage_type: str,
                                request: dict[str, Any], inputs: list[dict[str, str]],
                                outputs: list[dict[str, str]], status: str = "complete") -> dict[str, Any]:
    if stage_type not in _registry() or status != "complete":
        raise WorkflowError("unknown_stage_type", "Only registered complete workflow stage types can be committed.")
    roles = [item.get("role") for item in inputs if isinstance(item, dict)]
    if not inputs or len(roles) != len(inputs) or len(set(roles)) != len(roles):
        raise WorkflowError("invalid_stage_inputs", "Workflow stages require unique explicit input roles.")
    manifest = job["manifest"]
    record: dict[str, Any] = {"schema_version": "1.0", "stage_type": stage_type, "stage_id": stage_id,
        "job_id": manifest["job_id"], "input_identity": manifest["input_identity"],
        "standard_id": manifest["standard_id"], "edition": manifest["edition"],
        "source_sha256": manifest["source_sha256"], "request_sha256": hashlib.sha256(canonical_json(request)).hexdigest(),
        "inputs": inputs, "outputs": outputs, "status": status}
    record["manifest_sha256"] = workflow_stage_sha256(record)
    validate_workflow_document(record, "workflow_stage_manifest")
    return record


def _validate_record(record: dict[str, Any], stage_dir: Path, *, expected_stage_type: str | None,
                     required_outputs: set[str] | None, allow_controlled_test: bool) -> dict[str, Any]:
    schema = load_json(Path(__file__).resolve().parents[1] / "schemas" / "workflow_stage_manifest.schema.json")
    try:
        import jsonschema
        jsonschema.validate(record, schema)
    except Exception as error:
        raise WorkflowError("invalid_stage_manifest", "Workflow stage manifest does not match schema 1.0.") from error
    if record["manifest_sha256"] != workflow_stage_sha256(record) or record["status"] != "complete":
        raise WorkflowError("stage_conflict", "Workflow stage manifest failed integrity validation.")
    if record["stage_id"] != stage_dir.name or record["job_id"] != stage_dir.parent.parent.name:
        raise WorkflowError("stage_identity_mismatch", "Workflow stage identity does not match its path.")
    if expected_stage_type and record["stage_type"] != expected_stage_type:
        raise WorkflowError("wrong_stage_type", "Workflow stage type does not match the request.")
    registered = _registry()
    if record["stage_type"] not in registered:
        raise WorkflowError("unknown_stage_type", "Workflow stage type is not registered.")
    required = set(registered[record["stage_type"]])
    if required_outputs:
        required |= required_outputs
    outputs: dict[str, Path] = {}
    seen: set[str] = set()
    for item in record["outputs"]:
        relative = Path(item["path"])
        if relative.is_absolute() or not relative.parts or ".." in relative.parts or item["path"] in seen:
            raise WorkflowError("unsafe_output_path", "Workflow output paths must be unique safe relative paths.")
        seen.add(item["path"])
        path = resolve_local_path(str(stage_dir / relative), require_exists=True)
        if not is_within(path, stage_dir.resolve(strict=True)) or not path.is_file() or hash_file(path) != item["sha256"]:
            raise WorkflowError("stage_conflict", "A committed workflow output is missing or has changed.")
        outputs[item["path"]] = path
    if required - outputs.keys():
        raise WorkflowError("stage_outputs_missing", "Workflow stage is missing one or more registered outputs.")
    input_roles: set[str] = set()
    for item in record["inputs"]:
        if item["role"] in input_roles:
            raise WorkflowError("duplicate_input_role", "Workflow stage input roles must be unique.")
        input_roles.add(item["role"])
        path = resolve_local_path(item["path"], require_exists=True)
        if not path.is_file() or hash_file(path) != item["sha256"]:
            raise WorkflowError("stage_input_changed", "A workflow stage input changed after commit.")
    if "task.json" in outputs:
        task = load_json(outputs["task.json"])
        if task.get("execution_kind") == "controlled_test" and (task.get("input_kind") != "synthetic" or not allow_controlled_test):
            raise WorkflowError("controlled_test_forbidden", "Controlled-test workflow artifacts require synthetic input and explicit authorization.")
    return outputs


def validate_workflow_stage(stage_manifest_path: Path, *, expected_stage_type: str | None = None,
                            required_outputs: set[str] | None = None,
                            allow_controlled_test: bool = False) -> dict[str, Any]:
    path = resolve_local_path(str(stage_manifest_path), require_exists=True)
    stage_dir = path.parent
    if path.name != "stage-manifest.json" or stage_dir.parent.name != "workflow-stages":
        raise WorkflowError("invalid_stage_path", "Workflow stage manifest must be under workflow-stages.")
    job = validate_workflow_job(stage_dir.parent.parent / "manifest.json")
    record = load_json(path)
    manifest = job["manifest"]
    for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256"):
        if record.get(key) != manifest.get(key):
            raise WorkflowError("stage_registration_mismatch", "Workflow stage does not match current ready registration.")
    outputs = _validate_record(record, stage_dir, expected_stage_type=expected_stage_type,
                               required_outputs=required_outputs, allow_controlled_test=allow_controlled_test)
    return {"manifest": record, "output_paths": outputs, "job": job}


def commit_workflow_stage(*, stage_dir: Path, record: dict[str, Any], output_bytes: dict[str, bytes]) -> bool:
    required = set(_registry().get(str(record.get("stage_type")), []))
    if not required or required - output_bytes.keys():
        raise WorkflowError("stage_outputs_missing", "Stage commit lacks its registered mandatory output files.")
    declared: dict[str, str] = {}
    for item in record.get("outputs", []):
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            raise WorkflowError("invalid_stage_outputs", "Every workflow output declaration must contain path and sha256.")
        relative = Path(item["path"])
        if relative.is_absolute() or not relative.parts or ".." in relative.parts or item["path"] in declared:
            raise WorkflowError("unsafe_output_path", "Workflow output paths must be unique safe relative paths.")
        contents = output_bytes.get(item["path"])
        if contents is None or not isinstance(contents, bytes) or _hash_bytes(contents) != item["sha256"]:
            raise WorkflowError("output_hash_mismatch", "Committed output bytes do not match their manifest hashes.")
        declared[item["path"]] = item["sha256"]
    if set(declared) != set(output_bytes):
        raise WorkflowError("invalid_stage_outputs", "All staged output bytes must be declared exactly once.")
    if record.get("manifest_sha256") != workflow_stage_sha256(record) or record.get("stage_type") not in _registry():
        raise WorkflowError("invalid_stage_manifest", "Stage record self-hash or registered type is invalid.")
    if stage_dir.parent.name != "workflow-stages" or record.get("stage_id") != stage_dir.name:
        raise WorkflowError("stage_identity_mismatch", "Committed stage path and record identity do not match.")
    job = validate_workflow_job(stage_dir.parent.parent / "manifest.json")
    for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256"):
        if record.get(key) != job["manifest"].get(key):
            raise WorkflowError("stage_registration_mismatch", "Committed stage does not match its ready job registration.")
    if not stage_dir.is_absolute() or any(is_link_or_reparse(path) for path in (stage_dir.parent, stage_dir)):
        raise WorkflowError("unsafe_stage_path", "Workflow stage directories cannot be links or reparse points.")
    validate_workflow_document(record, "workflow_stage_manifest")
    input_roles: set[str] = set()
    for item in record["inputs"]:
        if item["role"] in input_roles:
            raise WorkflowError("duplicate_input_role", "Workflow stage input roles must be unique.")
        input_roles.add(item["role"])
        input_path = resolve_local_path(item["path"], require_exists=True)
        if not input_path.is_file() or hash_file(input_path) != item["sha256"]:
            raise WorkflowError("stage_input_changed", "A workflow stage input is missing or has changed before commit.")
    if stage_dir.exists():
        existing = validate_workflow_stage(stage_dir / "stage-manifest.json", expected_stage_type=record["stage_type"], allow_controlled_test=True)
        if existing["manifest"].get("request_sha256") == record["request_sha256"] and existing["manifest"] == record:
            return False
        raise WorkflowError("stage_conflict", "Workflow stage id already contains different or incomplete content.")
    stage_dir.mkdir(parents=True, exist_ok=False)
    for relative_name, contents in output_bytes.items():
        path = stage_dir / relative_name
        if path.is_absolute() and not is_within(path, stage_dir):
            raise WorkflowError("unsafe_output_path", "Workflow output path escapes its stage.")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(contents)
            stream.flush()
    (stage_dir / "stage-manifest.json").write_bytes(canonical_json(record))
    return True


def _hash_bytes(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


def validate_current_quality_chain(manifest_path: Path, source_advance_manifest_path: Path,
                                   candidate_stage_manifest_path: Path, block_ids: list[str], *,
                                   allow_controlled_test: bool, consumer_stage: str,
                                   quality_purpose: str = "ordinary_consume") -> dict[str, Any]:
    from source_advance import _recompute_committed
    from source_contract import validate_stage

    job = validate_workflow_job(manifest_path)
    advance_path = resolve_local_path(str(source_advance_manifest_path), require_exists=True)
    candidate_path = resolve_local_path(str(candidate_stage_manifest_path), require_exists=True)
    stage_dir = advance_path.parent
    snapshot, draft = _recompute_committed(job["manifest_path"], advance_path, job["manifest"])
    candidate_stage = validate_stage(candidate_path)
    if candidate_stage["manifest"].get("stage_type") not in {"source_text", "source_ocr"}:
        raise WorkflowError("wrong_candidate_stage", "Translation tasks require a source candidate stage.")
    roles = {item.get("role"): item.get("path") for item in validate_workflow_source_stage(advance_path).get("inputs", [])}
    bound_candidate = roles.get("candidate_stage_manifest")
    if not isinstance(bound_candidate, str) or resolve_local_path(bound_candidate, require_exists=True) != candidate_path:
        raise WorkflowError("candidate_stage_mismatch", "The candidate stage must be the one bound by the current source advance stage.")
    if not block_ids or len(set(block_ids)) != len(block_ids) or not set(block_ids) <= set(draft.get("ready_for_draft", [])):
        raise WorkflowError("block_not_ready", "Every requested translation block must be in the current #6 ready_for_draft scope.")
    candidate = load_json(candidate_stage["output_paths"]["candidates.json"])
    block_map = {block.get("block_id"): block for block in candidate.get("blocks", []) if isinstance(block, dict)}
    if not set(block_ids) <= block_map.keys():
        raise WorkflowError("candidate_block_missing", "A requested source block is absent from the candidate stage.")
    input_kind = draft.get("input_kind")
    execution_kind = draft.get("execution_kind")
    test_only = bool(draft.get("test_only") or input_kind == "synthetic" or execution_kind == "controlled_test")
    if input_kind not in {"synthetic", "user_provided"} or execution_kind not in {"actual_local", "controlled_test"} or not isinstance(test_only, bool):
        raise WorkflowError("source_evidence_unknown", "Candidate input and execution evidence must be explicit.")
    if execution_kind == "controlled_test" and (input_kind != "synthetic" or not allow_controlled_test):
        raise WorkflowError("controlled_test_forbidden", "Controlled tasks require synthetic input and explicit authorization.")
    if input_kind == "synthetic" and not allow_controlled_test:
        raise WorkflowError("controlled_test_forbidden", "Synthetic source tasks require explicit allow_controlled_test authorization.")
    from quality_control import assert_quality_consumable, resolve_quality_control
    if quality_purpose == "diagnostic_recheck":
        # This fixed historical-verification path is only for reconstructing an
        # already committed consumer while the outer quality resolver validates
        # the append-only chain. Re-entering that resolver here would recurse.
        # Callers cannot use this signature as ordinary-consumption authority.
        quality_epoch = hashlib.sha256(canonical_json([])).hexdigest()
        control = {"events": ["diagnostic chain validation is owned by the outer resolver"]}
    elif quality_purpose == "ordinary_consume":
        control = resolve_quality_control(job["manifest_path"], stage_kind=consumer_stage)
        quality_epoch = assert_quality_consumable(job["manifest_path"], stage_kind=consumer_stage)
    else:
        raise WorkflowError("quality_purpose_invalid", "Unknown fixed quality-check purpose.")
    candidate_record = candidate_stage["manifest"]
    deps = {"source_advance_manifest": hash_file(advance_path), "candidate_stage_manifest": hash_file(candidate_path),
            f"quality_epoch:{consumer_stage}": quality_epoch}
    for kind, files in (("advance", _recompute_output_paths(stage_dir)), ("candidate", candidate_stage["output_paths"])):
        for name, path in files.items():
            deps[f"{kind}:{name}"] = hash_file(path)
    return {"job": job, "snapshot": snapshot, "draft": draft, "candidate": candidate,
            "blocks": [block_map[block_id] for block_id in block_ids], "input_kind": input_kind,
            "execution_kind": execution_kind, "test_only": test_only, "dependency_hashes": dict(sorted(deps.items())),
            "candidate_manifest": candidate_record, "advance_manifest_path": advance_path,
            "candidate_manifest_path": candidate_path, "quality_epoch": quality_epoch,
            "quality_events_present": bool(control["events"]), "quality_purpose": quality_purpose}


def validate_pending_review_scope(manifest_path: Path, source_advance_manifest_path: Path,
                                  candidate_stage_manifest_path: Path, block_ids: list[str], *,
                                  allow_controlled_test: bool,
                                  quality_purpose: str = "ordinary_consume") -> dict[str, Any]:
    """Validate an explicit candidate-only scope while preserving its pending-review status."""
    from source_advance import _recompute_committed
    from source_contract import validate_stage
    from source_review import _validate_candidate

    job = validate_workflow_job(manifest_path)
    advance_path = resolve_local_path(str(source_advance_manifest_path), require_exists=True)
    candidate_path = resolve_local_path(str(candidate_stage_manifest_path), require_exists=True)
    from quality_control import assert_quality_consumable, resolve_quality_control
    if quality_purpose == "diagnostic_recheck":
        quality_epoch = hashlib.sha256(canonical_json([])).hexdigest()
        control = {"events": ["diagnostic chain validation is owned by the outer resolver"]}
    elif quality_purpose == "ordinary_consume":
        control = resolve_quality_control(job["manifest_path"], stage_kind="requirements")
        quality_epoch = assert_quality_consumable(job["manifest_path"], stage_kind="requirements")
    else:
        raise WorkflowError("quality_purpose_invalid", "Unknown fixed quality-check purpose.")
    _, draft = _recompute_committed(job["manifest_path"], advance_path, job["manifest"])
    advance = validate_workflow_source_stage(advance_path)
    roles = {item.get("role"): item.get("path") for item in advance.get("inputs", []) if isinstance(item, dict)}
    bound_candidate = roles.get("candidate_stage_manifest")
    if not isinstance(bound_candidate, str) or resolve_local_path(bound_candidate, require_exists=True) != candidate_path:
        raise WorkflowError("candidate_stage_mismatch", "Pending-review candidate must be the candidate bound by the current source advance stage.")
    candidate, outputs, candidate_stage = _validate_candidate(candidate_path, job["manifest"])
    block_map = {block.get("block_id"): block for block in candidate.get("blocks", []) if isinstance(block, dict)}
    if not block_ids or len(block_ids) != len(set(block_ids)) or not set(block_ids) <= block_map.keys():
        raise WorkflowError("pending_scope_invalid", "Pending-review block IDs must explicitly identify unique blocks in the validated candidate.")
    input_kind = candidate.get("input_kind")
    execution_kind = candidate.get("producer", {}).get("execution_kind")
    if input_kind not in {"synthetic", "user_provided"} or execution_kind not in {"actual_local", "controlled_test"}:
        raise WorkflowError("source_evidence_unknown", "Candidate input and execution evidence must be explicit.")
    if execution_kind == "controlled_test" and (input_kind != "synthetic" or not allow_controlled_test):
        raise WorkflowError("controlled_test_forbidden", "Controlled pending-review candidates require synthetic input and explicit authorization.")
    if input_kind == "synthetic" and not allow_controlled_test:
        raise WorkflowError("controlled_test_forbidden", "Synthetic pending-review candidates require explicit allow_controlled_test authorization.")
    dependencies = {"source_advance_manifest": hash_file(advance_path), "candidate_stage_manifest": hash_file(candidate_path)}
    dependencies.update({f"candidate:{name}": hash_file(path) for name, path in outputs.items()})
    return {"job": job, "draft": draft, "candidate": candidate, "candidate_manifest": candidate_stage,
            "blocks": [block_map[block_id] for block_id in block_ids], "input_kind": input_kind,
            "execution_kind": execution_kind, "test_only": bool(input_kind == "synthetic" or execution_kind == "controlled_test"),
            "dependency_hashes": dict(sorted({**dependencies, "quality_epoch:requirements": quality_epoch}.items())), "quality_epoch": quality_epoch, "advance_manifest_path": advance_path,
            "candidate_manifest_path": candidate_path, "source_mode": "pending_review",
            "quality_events_present": bool(control["events"]), "quality_purpose": quality_purpose}


def validate_workflow_source_stage(manifest_path: Path) -> dict[str, Any]:
    """Validate a source advance stage without exposing its private recomputation helper."""
    from source_contract import validate_stage

    return validate_stage(manifest_path, expected_stage_type="source_advance")["manifest"]


def _recompute_output_paths(stage_dir: Path) -> dict[str, Path]:
    return {name: stage_dir / name for name in ("machine-snapshot.json", "draft-input.json")}


def workflow_dependencies_match(current: dict[str, str], saved: dict[str, str], *, quality_events_present: bool,
                               quality_purpose: str = "ordinary_consume") -> bool:
    """Allow pre-quality dependency signatures only while the chain has no events."""
    if quality_purpose == "diagnostic_recheck":
        strip_epoch = lambda values: {key: value for key, value in values.items() if not key.startswith("quality_epoch:")}
        return strip_epoch(current) == strip_epoch(saved)
    if quality_purpose != "ordinary_consume":
        return False
    if current == saved:
        return True
    if quality_events_present or any(key.startswith("quality_epoch:") for key in saved):
        return False
    legacy = {key: value for key, value in current.items() if not key.startswith("quality_epoch:")}
    return legacy == saved
