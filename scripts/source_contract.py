"""Shared source-stage identity, integrity, and safe path operations."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
from typing import Any

from job_contract import (
    ContractError,
    canonical_json,
    hash_file,
    is_link_or_reparse,
    is_within,
    resolve_local_path,
    sha256_bytes,
    validate_job_id,
    validate_job_manifest,
)


_STAGE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def validate_stage_id(value: Any) -> str:
    """Validate a stage id as one safe, portable path component."""
    if not isinstance(value, str) or not _STAGE_ID.fullmatch(value) or value.endswith((".", " ")):
        raise ContractError("invalid_stage_id", "stage_id must be one safe path component.")
    if value.split(".", 1)[0].upper() in _DEVICE_NAMES:
        raise ContractError("invalid_stage_id", "stage_id cannot be a reserved Windows device name.")
    return value


def resolve_stage_directory(manifest: dict[str, Any], stage_id: str) -> Path:
    """Resolve the one permitted stage directory beneath a registered job."""
    job_dir = resolve_local_path(str(manifest["job_dir"]), require_exists=True)
    stage_root = job_dir / "source-stages"
    target = stage_root / validate_stage_id(stage_id)
    if target.parent != stage_root or not is_within(target, job_dir):
        raise ContractError("unsafe_stage_path", "Stage output must remain inside the registered job.")
    for path in (stage_root, target):
        if is_link_or_reparse(path):
            raise ContractError("unsafe_stage_path", "Stage paths cannot be links or reparse points.")
    if stage_root.exists() and not stage_root.is_dir():
        raise ContractError("unsafe_stage_path", "The stage root must be a directory.")
    if target.exists() and not target.is_dir():
        raise ContractError("unsafe_stage_path", "The stage target must be a directory.")
    return target


def request_sha256(request: dict[str, Any]) -> str:
    """Return the canonical content hash of a validated stage request."""
    return sha256_bytes(canonical_json(request))


def stage_manifest_sha256(value: dict[str, Any]) -> str:
    """Hash a stage manifest payload without its self-hash field."""
    payload = {key: item for key, item in value.items() if key != "manifest_sha256"}
    return sha256_bytes(canonical_json(payload))


def verify_stage_inputs(validated: dict[str, Any], expected: list[dict[str, str]]) -> None:
    """Revalidate registration and exact external input hashes before commit."""
    manifest_path = Path(validated["manifest_path"])
    current = validate_job_manifest(manifest_path)
    if current["manifest"].get("input_identity") != validated["manifest"].get("input_identity"):
        raise ContractError("input_changed", "Registered source identity changed during extraction.")
    for item in expected:
        path = resolve_local_path(item["path"], require_exists=True)
        if not path.is_file() or hash_file(path) != item["sha256"]:
            raise ContractError("input_changed", "A registered stage input changed during extraction.")


def artifact_inputs(manifest_path: Path, validated: dict[str, Any]) -> list[dict[str, str]]:
    """Bind the registered PDF and all #2 integrity-bearing artifacts."""
    manifest = validated["manifest"]
    job_dir = manifest_path.parent
    paths = [
        ("source_pdf", Path(str(manifest["source_pdf"]))),
        ("manifest", manifest_path),
        ("capabilities", job_dir / "capabilities.json"),
        ("preflight_report", job_dir / "preflight-report.json"),
        ("policy", Path(str(manifest["policy_path"]))),
    ]
    result: list[dict[str, str]] = []
    for role, path in paths:
        resolved = resolve_local_path(str(path), require_exists=True)
        if not resolved.is_file() or is_link_or_reparse(resolved):
            raise ContractError("unsafe_input", "Stage inputs must be regular local files.")
        result.append({"role": role, "path": str(resolved), "sha256": hash_file(resolved)})
    return result


def stable_block_id(input_identity: str, pdf_page: int, ordinal: int, kind: str) -> str:
    """Create a deterministic block id from the frozen identity and page order."""
    payload = [input_identity, pdf_page, ordinal, kind]
    return "B-" + hashlib.sha256(canonical_json(payload)).hexdigest()[:20]


def write_new_file(path: Path, contents: bytes) -> None:
    """Create and durably write one file without replacing existing bytes."""
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    parent = resolve_local_path(str(path.parent), require_exists=True)
    if is_link_or_reparse(parent):
        raise ContractError("unsafe_stage_path", "Stage output directories cannot be links or reparse points.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())


def verify_existing_stage(target: Path, request_hash: str) -> tuple[bool, dict[str, str]]:
    """Return idempotence for a complete, self-consistent committed stage."""
    from job_contract import load_json

    manifest_file = target / "stage-manifest.json"
    if is_link_or_reparse(target) or not target.is_dir() or is_link_or_reparse(manifest_file) or not manifest_file.is_file():
        raise ContractError("stage_conflict", "Existing stage is incomplete or unsafe; choose a new stage_id.")
    record = load_json(manifest_file)
    output_hashes = _validate_stage_record(record, target)
    if record.get("request_sha256") != request_hash:
        raise ContractError("stage_conflict", "stage_id already contains a different request; choose a new stage_id.")
    return True, output_hashes


def _validate_stage_record(record: dict[str, Any], stage_dir: Path) -> dict[str, str]:
    if record.get("schema_version") != "1.0" or record.get("manifest_sha256") != stage_manifest_sha256(record):
        raise ContractError("stage_conflict", "Existing stage manifest failed integrity validation.")
    if record.get("stage_id") != stage_dir.name or record.get("job_id") != stage_dir.parent.parent.name:
        raise ContractError("stage_conflict", "Stage manifest identity does not match its registered path.")
    if record.get("status") != "complete":
        raise ContractError("stage_conflict", "Only complete stages can be consumed.")
    inputs = record.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        raise ContractError("stage_conflict", "Stage input declaration is missing.")
    for item in inputs:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("sha256"), str):
            raise ContractError("stage_conflict", "Stage input declaration is invalid.")
        path = resolve_local_path(item["path"], require_exists=True)
        if not path.is_file() or hash_file(path) != item["sha256"]:
            raise ContractError("stage_conflict", "A stage input changed after commit.")
    outputs = record.get("outputs")
    if not isinstance(outputs, list):
        raise ContractError("stage_conflict", "Existing stage output declaration is invalid.")
    output_hashes: dict[str, str] = {}
    for item in outputs:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not isinstance(item.get("sha256"), str):
            raise ContractError("stage_conflict", "Existing stage output declaration is invalid.")
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ContractError("stage_conflict", "Existing stage output path is unsafe.")
        path = resolve_local_path(str(stage_dir / relative), require_exists=True)
        if not is_within(path, stage_dir.resolve(strict=True)) or not path.is_file() or hash_file(path) != item["sha256"]:
            raise ContractError("stage_conflict", "Existing stage output failed integrity validation.")
        output_hashes[item["path"]] = item["sha256"]
    stage_type = record.get("stage_type")
    required: set[str]
    if stage_type == "source_text":
        required = {"raw/extraction.json", "candidates.json", "inventory.json", "preview.md"}
    elif stage_type == "source_ocr":
        from job_contract import validate_job_manifest

        job = validate_job_manifest(stage_dir.parent.parent / "manifest.json")["manifest"]
        page_count = job.get("physical_pages")
        if not isinstance(page_count, int) or page_count < 1:
            raise ContractError("stage_conflict", "Registered physical page count is invalid.")
        required = {"raw/ocr.json", "backend-run.json", "candidates.json", "inventory.json", "preview.md"}
        required.update(f"pages/page-{page:04d}.png" for page in range(1, page_count + 1))
    elif stage_type == "source_review":
        required = {"coverage-report.json", "cards.json", "preview.md"}
    elif stage_type == "source_revision":
        required = {"request.json", "corrections.json", "candidates.json", "inventory.json", "revision-report.json", "preview.md"}
    elif stage_type == "source_advance":
        required = {"machine-snapshot.json", "draft-input.json"}
    else:
        required = set()
    if required - output_hashes.keys():
        raise ContractError("stage_conflict", "Existing stage is missing a required committed artifact.")
    if stage_type == "source_revision":
        from source_revision import revalidate_revision
        revalidate_revision(stage_dir, record, output_hashes)
    return output_hashes


def validate_stage(stage_manifest_path: Path, *, expected_stage_type: str | None = None) -> dict[str, Any]:
    """Load a committed stage and verify its own, input, and output hashes.

    Later pipeline CLIs should use this public boundary for every predecessor.
    The returned output paths are resolved paths inside the committed stage.
    """
    from job_contract import load_json

    manifest_path = resolve_local_path(str(stage_manifest_path), require_exists=True)
    if manifest_path.name != "stage-manifest.json" or is_link_or_reparse(manifest_path):
        raise ContractError("invalid_stage_manifest_path", "A regular stage-manifest.json is required.")
    stage_dir = manifest_path.parent
    record = load_json(manifest_path)
    if stage_dir.parent.name != "source-stages":
        raise ContractError("invalid_stage_path", "Stages must be stored below the registered job's source-stages directory.")
    from job_contract import validate_job_manifest

    registration = validate_job_manifest(stage_dir.parent.parent / "manifest.json")
    job_manifest = registration["manifest"]
    if (
        record.get("job_id") != job_manifest.get("job_id")
        or record.get("input_identity") != job_manifest.get("input_identity")
        or record.get("source_sha256") != job_manifest.get("source_sha256")
    ):
        raise ContractError("stage_registration_mismatch", "Stage identity does not match its ready job registration.")
    if expected_stage_type is not None and record.get("stage_type") != expected_stage_type:
        raise ContractError("wrong_stage_type", "The predecessor stage type does not match the request.")
    hashes = _validate_stage_record(record, stage_dir)
    return {"manifest": record, "output_paths": {name: stage_dir / name for name in hashes}}
