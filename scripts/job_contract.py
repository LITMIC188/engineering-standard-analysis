"""Stable validation and path helpers shared by job-oriented CLIs.

Public entry points: :func:`load_json`, :func:`resolve_local_path`,
:func:`validate_policy`, :func:`hash_file`, and :func:`canonical_json`.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any


class ContractError(ValueError):
    """A request or configured filesystem boundary violates the contract."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContractError("duplicate_json_key", "JSON contains a duplicate object key.")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise ContractError("invalid_json_number", "JSON contains a non-finite number.")


def load_json(path: Path) -> dict[str, Any]:
    """Read a JSON object while rejecting duplicate keys and NaN/Infinity."""
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_object_pairs,
            parse_constant=_reject_constant,
        )
    except ContractError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ContractError("invalid_json", "A required JSON file could not be read.") from error
    if not isinstance(value, dict):
        raise ContractError("invalid_json_shape", "A JSON object is required.")
    return value


def load_json_bytes(data: bytes) -> dict[str, Any]:
    """Parse JSON bytes with the same strict rules as :func:`load_json`."""
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_object_pairs, parse_constant=_reject_constant)
    except ContractError:
        raise
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ContractError("invalid_json", "A required JSON file could not be read.") from error
    if not isinstance(value, dict):
        raise ContractError("invalid_json_shape", "A JSON object is required.")
    return value


def canonical_json(value: Any) -> bytes:
    """Serialize JSON consistently for fingerprints and integrity checks."""
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _has_reparse_attribute(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    attrs = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(os, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return path.is_symlink() or bool(attrs & reparse_flag)


def is_link_or_reparse(path: Path) -> bool:
    """Public check for a path entry that must not be followed."""
    return _has_reparse_attribute(path)


def require_regular_file(path: Path) -> None:
    """Refuse missing, non-file, symbolic-link, or reparse-point entries."""
    if is_link_or_reparse(path) or not path.is_file():
        raise ContractError("unsafe_artifact", "An expected regular file is missing or is a link/reparse point.")


def resolve_local_path(value: str, *, require_exists: bool = False) -> Path:
    """Return a normalized absolute path, refusing links/reparse points in it."""
    if not isinstance(value, str) or not value.strip():
        raise ContractError("invalid_path", "A non-empty local path is required.")
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        raise ContractError("invalid_path", "Paths must be absolute.")
    # Check each existing lexical component before resolve() follows a link.
    absolute = Path(os.path.abspath(candidate))
    parts = absolute.parts
    current = Path(parts[0])
    for component in parts[1:]:
        current = current / component
        if _has_reparse_attribute(current):
            raise ContractError("unsafe_path", "Paths containing symbolic links or reparse points are not allowed.")
    if require_exists and not absolute.exists():
        raise ContractError("path_missing", "A configured local path does not exist.")
    return absolute.resolve(strict=False)


def is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def paths_overlap(left: Path, right: Path) -> bool:
    return is_within(left, right) or is_within(right, left)


_JOB_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def validate_job_id(value: Any) -> str:
    if not isinstance(value, str) or not _JOB_ID.fullmatch(value) or value.endswith((".", " ")):
        raise ContractError("invalid_job_id", "job_id must be one safe path component.")
    if value.split(".", 1)[0].upper() in _WINDOWS_DEVICES:
        raise ContractError("invalid_job_id", "job_id cannot be a reserved Windows device name.")
    return value


def validate_policy(policy: dict[str, Any]) -> dict[str, list[Path]]:
    if policy.get("schema_version") != "1.0":
        raise ContractError("unsupported_policy_version", "Policy schema_version must be '1.0'.")
    roots: dict[str, list[Path]] = {}
    for key in ("job_roots", "review_vault_roots", "production_roots"):
        values = policy.get(key)
        if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
            raise ContractError("invalid_policy", f"Policy field {key} must be an array of paths.")
        roots[key] = [resolve_local_path(item, require_exists=key != "production_roots") for item in values]
        if key != "review_vault_roots" and not roots[key]:
            raise ContractError("invalid_policy", f"Policy field {key} cannot be empty.")
    all_roots = [root for values in roots.values() for root in values]
    for index, left in enumerate(all_roots):
        if any(paths_overlap(left, right) for right in all_roots[index + 1 :]):
            raise ContractError("unsafe_policy", "Configured job, review, and production path scopes overlap.")
    return roots


def validate_job_manifest(manifest_path: Path, *, require_ready: bool = True, verify_source: bool = True) -> dict[str, Any]:
    """Validate a committed #2 registration for safe downstream consumption.

    This is the stable shared seam for later job CLIs. It checks the manifest,
    all companion artifact hashes, the selected policy boundary, and (by
    default) that the source PDF still matches its registered SHA256.
    """
    manifest_file = resolve_local_path(str(manifest_path), require_exists=True)
    if _has_reparse_attribute(manifest_file):
        raise ContractError("unsafe_artifact", "Manifest files cannot be symbolic links or reparse points.")
    require_regular_file(manifest_file)
    job_dir = manifest_file.parent
    names = ("manifest.json", "capabilities.json", "preflight-report.json")
    files = {name: job_dir / name for name in names}
    for path in files.values():
        require_regular_file(path)
    manifest = load_json(files["manifest.json"])
    capabilities = load_json(files["capabilities.json"])
    report = load_json(files["preflight-report.json"])
    if manifest.get("schema_version") != "1.0" or capabilities.get("schema_version") != "1.0" or report.get("schema_version") != "1.0":
        raise ContractError("invalid_artifact_version", "Registration artifacts must use schema_version '1.0'.")
    status = manifest.get("status")
    if status not in ({"ready"} if require_ready else {"ready", "blocked"}) or report.get("status") != status:
        raise ContractError("registration_not_ready", "Registration is incomplete or is not ready for downstream use.")
    if manifest.get("job_dir") != str(job_dir) or manifest.get("job_id") != job_dir.name:
        raise ContractError("registration_path_mismatch", "Manifest job identity does not match its directory.")
    validate_job_id(manifest.get("job_id"))
    if manifest_file.name != "manifest.json":
        raise ContractError("invalid_manifest_path", "Manifest must be named manifest.json.")
    source = resolve_local_path(str(manifest.get("source_pdf", "")), require_exists=True)
    policy_path = resolve_local_path(str(manifest.get("policy_path", "")), require_exists=True)
    if policy_path.is_file() is False or source.is_file() is False:
        raise ContractError("registration_input_missing", "Registered source and policy must be regular local files.")
    if hash_file(policy_path) != manifest.get("policy_sha256"):
        raise ContractError("policy_hash_mismatch", "Registered policy contents have changed.")
    policy = load_json(policy_path)
    roots = validate_policy(policy)
    job_root = resolve_local_path(str(manifest.get("job_dir"))).parent
    if job_root not in roots["job_roots"] or job_dir != job_root / manifest["job_id"]:
        raise ContractError("job_root_not_allowed", "Registered job directory is outside its selected allowed root.")
    if any(paths_overlap(job_root, root) for root in roots["production_roots"] + roots["review_vault_roots"]):
        raise ContractError("unsafe_target", "Registered job directory overlaps a protected root.")
    if any(paths_overlap(source.parent, root) for root in roots["job_roots"] + roots["production_roots"] + roots["review_vault_roots"]):
        raise ContractError("source_job_scope_overlap", "Registered source directory overlaps a protected output scope.")
    if manifest.get("source_sha256") != hash_file(source) and verify_source:
        raise ContractError("source_hash_mismatch", "Registered source contents have changed.")
    source_hash = manifest.get("source_sha256")
    if not isinstance(source_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", source_hash):
        raise ContractError("invalid_source_hash", "Manifest source SHA256 is invalid.")
    expected_identity = sha256_bytes(canonical_json([manifest.get("standard_id"), manifest.get("edition"), source_hash]))
    if manifest.get("input_identity") != expected_identity:
        raise ContractError("input_identity_mismatch", "Manifest input identity does not match its source fields.")
    if not isinstance(manifest.get("standard_id"), str) or not manifest["standard_id"].strip():
        raise ContractError("invalid_manifest", "Manifest standard_id is missing.")
    if not isinstance(manifest.get("edition"), str) or not manifest["edition"].strip():
        raise ContractError("invalid_manifest", "Manifest edition is missing.")
    pages = manifest.get("physical_pages")
    if status == "ready" and (not isinstance(pages, int) or isinstance(pages, bool) or pages < 1):
        raise ContractError("invalid_page_count", "A ready registration must contain a physical page count.")
    if status == "blocked" and pages is not None:
        raise ContractError("invalid_page_count", "A blocked registration cannot claim a completed page count.")
    if capabilities.get("ocr_executed") is not False or capabilities.get("network_performed") is not False:
        raise ContractError("invalid_capabilities", "Registration must not claim OCR or network execution.")
    artifact_hashes = report.get("artifact_sha256")
    if not isinstance(artifact_hashes, dict):
        raise ContractError("missing_artifact_hashes", "Preflight report lacks artifact integrity hashes.")
    for name in ("manifest.json", "capabilities.json"):
        if artifact_hashes.get(name) != hash_file(files[name]):
            raise ContractError("artifact_hash_mismatch", "A committed registration artifact has changed.")
    digest = report.get("report_sha256")
    report_payload = {key: value for key, value in report.items() if key != "report_sha256"}
    if digest != sha256_bytes(canonical_json(report_payload)):
        raise ContractError("report_hash_mismatch", "Preflight report integrity check failed.")
    if report.get("output_files") != list(names):
        raise ContractError("invalid_output_list", "Preflight report output list is incomplete.")
    if report.get("input_sha256_before") != source_hash:
        raise ContractError("source_hash_mismatch", "Preflight report and manifest source hashes disagree.")
    input_after = report.get("input_sha256_after")
    unchanged = report.get("input_unchanged")
    if not isinstance(input_after, str) or not re.fullmatch(r"[0-9a-f]{64}", input_after) or not isinstance(unchanged, bool):
        raise ContractError("invalid_source_hash", "Preflight report source hash fields are invalid.")
    if unchanged and input_after != source_hash:
        raise ContractError("source_hash_mismatch", "Preflight report claims unchanged bytes with different hashes.")
    if status == "ready" and report.get("input_unchanged") is not True:
        raise ContractError("invalid_ready_report", "A ready registration must prove the source stayed unchanged.")
    if not isinstance(report.get("code"), str) or not report["code"] or not isinstance(report.get("next_steps"), list) or any(not isinstance(step, str) for step in report["next_steps"]):
        raise ContractError("invalid_preflight_report", "Preflight report status details are invalid.")
    if status == "ready" and report["code"] != "ready":
        raise ContractError("invalid_preflight_report", "Ready status must use the ready code.")
    if status == "blocked" and report["code"] == "ready":
        raise ContractError("invalid_preflight_report", "Blocked status cannot use the ready code.")
    return {"manifest": manifest, "capabilities": capabilities, "report": report}
