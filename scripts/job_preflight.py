"""Register a source PDF and produce an isolated, read-only preflight record."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

from job_contract import (
    ContractError,
    canonical_json,
    hash_file,
    is_link_or_reparse,
    is_within,
    load_json,
    load_json_bytes,
    paths_overlap,
    require_regular_file,
    resolve_local_path,
    sha256_bytes,
    validate_job_id,
    validate_job_manifest,
    validate_policy,
)


EXIT_CODES = {"ready": 0, "blocked": 2, "rejected": 3, "conflict": 4}
REQUEST_FIELDS = {"schema_version", "job_id", "standard_id", "edition", "source_pdf", "job_root", "policy_path"}
OUTPUT_NAMES = ("manifest.json", "capabilities.json", "preflight-report.json")


class PdfReadError(Exception):
    def __init__(self, code: str, steps: list[str], attempts: list[dict[str, Any]]) -> None:
        super().__init__(code)
        self.code = code
        self.steps = steps
        self.attempts = attempts


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContractError("invalid_request", f"{field} must be a non-empty string.")
    return value


def _request(path: Path) -> dict[str, Any]:
    request = load_json(path)
    if set(request) != REQUEST_FIELDS:
        raise ContractError("invalid_request_fields", "Request fields do not match the preflight contract.")
    if request["schema_version"] != "1.0":
        raise ContractError("unsupported_schema_version", "Request schema_version must be '1.0'.")
    request["job_id"] = validate_job_id(request["job_id"])
    request["standard_id"] = _string(request["standard_id"], "standard_id")
    request["edition"] = _string(request["edition"], "edition")
    return request


def _pdf_page_count(source: Path) -> tuple[int, str, list[dict[str, Any]]]:
    attempts: list[dict[str, Any]] = []
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        try:
            reader = PdfReader(str(source), strict=True)
            if reader.is_encrypted:
                raise ValueError("encrypted")
            pages = len(reader.pages)
            if pages < 1:
                raise ValueError("empty")
            attempts.append({"component": "pypdf", "available": True, "status": "ok"})
            return pages, "pypdf", attempts
        except Exception:
            attempts.append({"component": "pypdf", "available": True, "status": "failed"})
    except ImportError:
        attempts.append({"component": "pypdf", "available": False, "status": "missing"})

    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo:
        try:
            result = subprocess.run(
                [pdfinfo, str(source)], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
                check=False,
            )
            match = re.search(r"^Pages:\s+(\d+)\s*$", result.stdout, flags=re.MULTILINE)
            if result.returncode == 0 and match and int(match.group(1)) > 0:
                attempts.append({"component": "pdfinfo", "available": True, "status": "ok"})
                return int(match.group(1)), "pdfinfo", attempts
            attempts.append({"component": "pdfinfo", "available": True, "status": "failed"})
        except (OSError, subprocess.TimeoutExpired):
            attempts.append({"component": "pdfinfo", "available": True, "status": "failed"})
    else:
        attempts.append({"component": "pdfinfo", "available": False, "status": "missing"})

    available = any(item["available"] for item in attempts)
    if not available:
        raise PdfReadError(
            "pdf_reader_missing",
            ["Provide an already installed local pypdf package or pdfinfo executable, then retry using a new job_id."],
            attempts,
        )
    raise PdfReadError(
        "pdf_unreadable",
        ["Check that the PDF is valid, unencrypted, and readable by a local pypdf or pdfinfo installation; retry with a new job_id."],
        attempts,
    )


def _identity(standard_id: str, edition: str, source_sha256: str) -> str:
    return sha256_bytes(canonical_json([standard_id, edition, source_sha256]))


def _request_fingerprint(request: dict[str, Any], source: Path, job_root: Path, policy: Path, policy_sha: str) -> str:
    value = {
        "schema_version": request["schema_version"],
        "job_id": request["job_id"],
        "standard_id": request["standard_id"],
        "edition": request["edition"],
        "source_pdf": str(source),
        "job_root": str(job_root),
        "policy_path": str(policy),
        "policy_sha256": policy_sha,
    }
    return sha256_bytes(canonical_json(value))


def _stdout_result(status: str, code: str, job_id: str, outputs: list[str], steps: list[str], artifact_sha256: dict[str, str] | None = None) -> int:
    result: dict[str, Any] = {
        "status": status,
        "code": code,
        "job_id": job_id,
        "output_files": outputs,
        "next_steps": steps,
    }
    if artifact_sha256 is not None:
        result["artifact_sha256"] = artifact_sha256
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return EXIT_CODES[status]


def _error(status: str, code: str, message: str, job_id: str = "", steps: list[str] | None = None) -> int:
    return _stdout_result(status, code, job_id, [], steps or [message])


def _existing(target: Path, fingerprint: str, source_sha: str, policy_sha: str, job_id: str) -> int:
    if is_link_or_reparse(target):
        return _error("rejected", "unsafe_target", "The existing target is a link or reparse point.", job_id)
    paths = {name: target / name for name in OUTPUT_NAMES}
    if not target.is_dir() or any(is_link_or_reparse(path) or not path.is_file() for path in paths.values()):
        return _error("conflict", "incomplete_existing_job", "Existing job content is incomplete; inspect it and retry with a new job_id.", job_id)
    try:
        validated = validate_job_manifest(paths["manifest.json"], require_ready=False)
        manifest = validated["manifest"]
        report = validated["report"]
        if manifest.get("request_fingerprint") != fingerprint:
            return _error("conflict", "job_id_conflict", "job_id already contains a different request; use a new job_id.", job_id)
        if manifest.get("source_sha256") != source_sha or manifest.get("policy_sha256") != policy_sha:
            return _error("conflict", "registered_input_changed", "The registered source or policy changed; use a new job_id.", job_id)
        hashes = {name: hash_file(path) for name, path in paths.items()}
        return _stdout_result(str(report["status"]), str(report["code"]), job_id, list(OUTPUT_NAMES), list(report["next_steps"]), hashes)
    except ContractError as error:
        if error.code in {"source_hash_mismatch", "policy_hash_mismatch"}:
            return _error("conflict", "registered_input_changed", "The registered source or policy changed; use a new job_id.", job_id)
        return _error("conflict", "corrupt_existing_job", "Existing job artifacts failed integrity validation; inspect them and retry with a new job_id.", job_id)
    except (OSError, ValueError, KeyError, TypeError):
        return _error("conflict", "corrupt_existing_job", "Existing job artifacts failed integrity validation; inspect them and retry with a new job_id.", job_id)


def _write_bytes(path: Path, data: bytes) -> None:
    with path.open("xb") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())


def register(request_path: Path) -> int:
    try:
        request = _request(request_path)
        policy_path = resolve_local_path(_string(request["policy_path"], "policy_path"), require_exists=True)
        source = resolve_local_path(_string(request["source_pdf"], "source_pdf"), require_exists=True)
        job_root = resolve_local_path(_string(request["job_root"], "job_root"), require_exists=True)
        if not source.is_file() or source.suffix.lower() != ".pdf":
            raise ContractError("invalid_source", "source_pdf must be an existing PDF file.")
        if not job_root.is_dir():
            raise ContractError("invalid_job_root", "job_root must be an existing directory.")
        policy_data = policy_path.read_bytes()
        policy = load_json_bytes(policy_data)
        roots = validate_policy(policy)
        if job_root not in roots["job_roots"]:
            raise ContractError("job_root_not_allowed", "job_root must match one configured job root.")
        source_directory = source.parent
        if any(paths_overlap(source_directory, root) for root in roots["production_roots"]):
            raise ContractError("source_in_production_scope", "Source files under production roots cannot be registered.")
        if any(paths_overlap(source_directory, root) for root in roots["job_roots"]):
            raise ContractError("source_job_scope_overlap", "The source directory and job output roots must be separate.")
        if any(paths_overlap(source_directory, root) for root in roots["review_vault_roots"]):
            raise ContractError("source_review_scope_overlap", "The source directory and independent review roots must be separate.")
        target = resolve_local_path(str(job_root / request["job_id"]))
        if not is_within(target, job_root) or target.parent != job_root:
            raise ContractError("unsafe_target", "The job target must be one child of the selected job root.")
        if _target_has_reparse_ancestor(target, job_root):
            raise ContractError("unsafe_target", "The job target path contains a link or reparse point.")
        if any(paths_overlap(target, root) for root in roots["production_roots"] + roots["review_vault_roots"]):
            raise ContractError("unsafe_target", "The job target overlaps a protected root.")
        if target.exists():
            source_sha = hash_file(source)
            policy_sha = sha256_bytes(policy_data)
            fingerprint = _request_fingerprint(request, source, job_root, policy_path, policy_sha)
            return _existing(target, fingerprint, source_sha, policy_sha, request["job_id"])
        source_sha_before = hash_file(source)
        policy_sha = sha256_bytes(policy_data)
        fingerprint = _request_fingerprint(request, source, job_root, policy_path, policy_sha)
        input_identity = _identity(request["standard_id"], request["edition"], source_sha_before)
        next_steps: list[str] = []
        attempts: list[dict[str, Any]] = []
        status = "ready"
        code = "ready"
        physical_pages: int | None = None
        selected_reader: str | None = None
        try:
            physical_pages, selected_reader, attempts = _pdf_page_count(source)
        except PdfReadError as error:
            status = "blocked"
            code = error.code
            next_steps = error.steps
            attempts = error.attempts
        source_sha_after = hash_file(source)
        if source_sha_before != source_sha_after:
            status = "blocked"
            code = "source_changed_during_preflight"
            physical_pages = None
            next_steps = ["Keep the original PDF unchanged, verify its SHA256, and retry using a new job_id."]
        policy_sha_after = hash_file(policy_path)
        if policy_sha_after != policy_sha:
            raise ContractError("policy_changed_during_preflight", "Policy changed during preflight; retry with a new request.")

        duplicate_job_ids: list[str] = []
        for sibling in job_root.iterdir():
            if sibling == target or not sibling.is_dir() or _target_has_reparse_ancestor(sibling, job_root):
                continue
            existing_manifest = sibling / "manifest.json"
            if existing_manifest.is_file() and not is_link_or_reparse(existing_manifest):
                try:
                    previous = validate_job_manifest(existing_manifest, require_ready=False)["manifest"]
                    if previous.get("input_identity") == input_identity:
                        duplicate_job_ids.append(sibling.name)
                except ContractError:
                    continue

        manifest = {
            "schema_version": "1.0",
            "job_id": request["job_id"],
            "input_identity": input_identity,
            "duplicate_input": bool(duplicate_job_ids),
            "duplicate_job_ids": sorted(duplicate_job_ids),
            "standard_id": request["standard_id"],
            "edition": request["edition"],
            "source_pdf": str(source),
            "source_sha256": source_sha_before,
            "physical_pages": physical_pages,
            "policy_path": str(policy_path),
            "policy_sha256": policy_sha,
            "job_dir": str(target),
            "request_fingerprint": fingerprint,
            "status": status,
        }
        capabilities = {
            "schema_version": "1.0",
            "pdf_readers": attempts,
            "page_count_method": selected_reader,
            "ocr_executed": False,
            "network_performed": False,
        }
        manifest_bytes = canonical_json(manifest)
        capability_bytes = canonical_json(capabilities)
        report: dict[str, Any] = {
            "schema_version": "1.0",
            "status": status,
            "code": code,
            "next_steps": next_steps,
            "output_files": list(OUTPUT_NAMES),
            "input_sha256_before": source_sha_before,
            "input_sha256_after": source_sha_after,
            "input_unchanged": source_sha_before == source_sha_after,
            "artifact_sha256": {
                "manifest.json": sha256_bytes(manifest_bytes),
                "capabilities.json": sha256_bytes(capability_bytes),
            },
        }
        report["report_sha256"] = sha256_bytes(canonical_json(report))
        report_bytes = canonical_json(report)
        artifact_data = {
            "manifest.json": manifest_bytes,
            "capabilities.json": capability_bytes,
            "preflight-report.json": report_bytes,
        }
        if hash_file(source) != source_sha_after or hash_file(policy_path) != policy_sha:
            return _error("conflict", "commit_precondition_changed", "An input changed during registration; retry with a new job_id.", request["job_id"])
        # mkdir is the cross-platform exclusive claim. The manifest is written last
        # as the commit marker; a crash leaves an incomplete directory that cannot
        # be consumed or overwritten on a later attempt.
        try:
            target.mkdir(mode=0o700)
        except FileExistsError:
            return _existing(target, fingerprint, source_sha_after, policy_sha, request["job_id"])
        try:
            for name in ("capabilities.json", "preflight-report.json", "manifest.json"):
                _write_bytes(target / name, artifact_data[name])
        except OSError:
            return _error("conflict", "write_failed", "Output commit failed; inspect the incomplete directory and retry with a new job_id.", request["job_id"])
        output_hashes = {name: sha256_bytes(data) for name, data in artifact_data.items()}
        return _stdout_result(status, code, request["job_id"], list(OUTPUT_NAMES), next_steps, output_hashes)
    except ContractError as error:
        status = "conflict" if error.code in {"policy_changed_during_preflight", "write_failed"} else "rejected"
        return _error(status, error.code, str(error))
    except OSError:
        return _error("rejected", "filesystem_error", "A required local file or directory could not be accessed.")


def _target_has_reparse_ancestor(target: Path, stop: Path) -> bool:
    current = target
    while current != stop:
        try:
            info = current.lstat()
        except FileNotFoundError:
            current = current.parent
            continue
        attrs = getattr(info, "st_file_attributes", 0)
        flag = getattr(os, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if current.is_symlink() or attrs & flag:
            return True
        current = current.parent
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_parser = subparsers.add_parser("register", help="register and preflight a source PDF")
    register_parser.add_argument("--request", required=True, type=Path, help="JSON request file")
    args = parser.parse_args(argv)
    return register(args.request)


if __name__ == "__main__":
    raise SystemExit(main())
