"""Extract traceable, unreviewed text candidates from a registered PDF."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import re
import sys
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path, sha256_bytes, validate_job_manifest
from json_io import configure_utf8_output
from source_contract import (
    artifact_inputs,
    request_sha256,
    resolve_stage_directory,
    stable_block_id,
    stage_manifest_sha256,
    verify_existing_stage,
    verify_stage_inputs,
    write_new_file,
)


EXIT_CODES = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}
REQUEST_FIELDS = {"schema_version", "manifest_path", "stage_id", "source_lang", "input_kind"}
OUTPUT_FILES = ["raw/extraction.json", "candidates.json", "inventory.json", "preview.md", "stage-manifest.json"]
INVENTORY_DOMAINS = ("pages", "chapters", "normative_annexes", "tables", "figures", "references")


def _response(status: str, code: str, output_files: list[str] | None = None, message: str | None = None) -> int:
    payload: dict[str, Any] = {
        "status": status,
        "code": code,
        "output_files": output_files or [],
        "next_steps": [] if status == "complete" else [message or "Inspect the request and registered inputs, then retry with a new stage_id."],
    }
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return EXIT_CODES[status]


def _request(path: Path) -> dict[str, Any]:
    value = load_json(path)
    if set(value) != REQUEST_FIELDS:
        raise ContractError("invalid_request_fields", "Request fields do not match source_text schema 1.0.")
    if value.get("schema_version") != "1.0":
        raise ContractError("unsupported_schema_version", "Request schema_version must be '1.0'.")
    for key in ("manifest_path", "stage_id", "source_lang"):
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ContractError("invalid_request", f"{key} must be a non-empty string.")
    if value.get("input_kind") not in {"synthetic", "user_provided"}:
        raise ContractError("invalid_request", "input_kind must be synthetic or user_provided.")
    return value


def _page_has_image(page: Any) -> bool | None:
    try:
        resources = page.get("/Resources")
        xobjects = resources.get("/XObject") if resources else None
        if xobjects:
            for key in xobjects:
                obj = xobjects[key].get_object()
                if obj.get("/Subtype") == "/Image":
                    return True
    except Exception:
        return None
    return False


def _item_id(domain: str, source: dict[str, Any], label: str) -> str:
    digest = hashlib.sha256(canonical_json([domain, source, label])).hexdigest()[:20]
    return f"I-{digest}"


def _inventory_item(domain: str, label: str, source: dict[str, Any], status: str, evidence_refs: list[str]) -> dict[str, Any]:
    return {
        "item_id": _item_id(domain, source, label),
        "kind": domain,
        "label": label,
        "source": source,
        "status": status,
        "evidence_refs": evidence_refs,
    }


def _build_inventory(manifest: dict[str, Any], pages: list[dict[str, Any]], blocks: list[dict[str, Any]]) -> dict[str, Any]:
    domains: dict[str, dict[str, Any]] = {name: {"status": "unknown", "items": []} for name in INVENTORY_DOMAINS}
    source_file = str(manifest["source_pdf"])
    source_sha = str(manifest["source_sha256"])
    block_by_page: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        block_by_page.setdefault(int(block["source"]["pdf_page"]), []).append(block)

    for page in pages:
        page_no = int(page["pdf_page"])
        page_source = {"file": source_file, "sha256": source_sha, "pdf_page": page_no, "block_ids": list(page["block_ids"])}
        label = f"PDF physical page {page_no}; text status: {page['text_status']}"
        domains["pages"]["items"].append(_inventory_item("pages", label, page_source, "candidate" if page["text_status"] == "extracted" else "unknown", [f"raw/pages/{page_no}"]))
        page_blocks = block_by_page.get(page_no, [])
        text = "\n".join(str(item["original_text"]) for item in page_blocks)
        detected: dict[str, list[tuple[str, dict[str, Any]]]] = {name: [] for name in INVENTORY_DOMAINS[1:]}
        for block in page_blocks:
            block_source = {"file": source_file, "sha256": source_sha, "pdf_page": page_no, "block_ids": [block["block_id"]]}
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            chapter_pattern = re.compile(r"^(?:\d+(?:\.\d+)*\s+\S|(?:chapter|section)\s+\S)", re.I)
            for line in str(block["original_text"]).splitlines():
                candidate = line.strip()
                if candidate and chapter_pattern.match(candidate):
                    detected["chapters"].append((candidate, block_source))
            if re.search(r"\b(?:appendix|annex)\s+[A-Z0-9]+", text, re.I):
                detected["normative_annexes"].append((next((line for line in lines if re.search(r"\b(?:appendix|annex)\s+[A-Z0-9]+", line, re.I)), "Annex or appendix candidate"), block_source))
            for line in lines:
                if re.match(r"^(?:table|tab\.)\s*\d+", line, re.I):
                    detected["tables"].append((line, block_source))
                if re.match(r"^(?:figure|fig\.)\s*\d+", line, re.I):
                    detected["figures"].append((line, block_source))
                if re.match(r"^(?:references|bibliography)\s*$", line, re.I) or re.match(r"^\[\d+\]\s+", line):
                    detected["references"].append((line, block_source))
        for domain, items in detected.items():
            for candidate_label, candidate_source in items:
                domains[domain]["items"].append(_inventory_item(domain, candidate_label, candidate_source, "candidate", [f"candidate-block:{candidate_source['block_ids'][0]}"]))

    for domain, record in domains.items():
        if not record["items"]:
            unknown_source: dict[str, Any] = {"file": source_file, "sha256": source_sha, "pdf_page": None, "block_ids": []}
            record["items"].append(_inventory_item(domain, f"No {domain} candidates detected; presence remains unknown.", unknown_source, "unknown", []))
        record["status"] = "candidate_scan_only" if all(item["status"] == "candidate" for item in record["items"]) else "unknown"
    item_ids = [item["item_id"] for domain in domains.values() for item in domain["items"]]
    if len(item_ids) != len(set(item_ids)):
        raise ContractError("inventory_id_collision", "Stable inventory id collision detected; no inventory was committed.")
    return {"schema_version": "1.0", "source_sha256": source_sha, "domains": domains}


def _preview(candidates: dict[str, Any], pages: list[dict[str, Any]]) -> str:
    lines = ["# Text extraction candidates", "", "> Draft only — not source checked, reviewed, complete, or approved.", ""]
    for page in pages:
        lines.extend([f"## PDF page {page['pdf_page']}", "", f"Status: {page['text_status']}"])
        if page["warnings"]:
            lines.append("Warnings: " + "; ".join(page["warnings"]))
        page_blocks = [block for block in candidates["blocks"] if block["source"]["pdf_page"] == page["pdf_page"]]
        if not page_blocks:
            lines.extend(["", "[No extractable text block on this physical page; content remains unreviewed.]", ""])
            continue
        for block in page_blocks:
            lines.extend(["", f"### {block['block_id']} · {block['source']['locator']}", "", "```text", block["original_text"], "```", ""])
    lines.extend(["## Inventory notice", "", "Chapter, annex, table, figure, and reference findings are candidates only. An empty scan result remains unknown. Image content, complex layout, and embedded PDF attachments were not extracted or verified.", ""])
    return "\n".join(lines)


def _extract(request: dict[str, Any], validated: dict[str, Any], stage_id: str) -> dict[str, bytes]:
    try:
        from pypdf import PdfReader
    except ImportError as error:
        raise ContractError("pdf_text_reader_missing", "Install or provide the already available local pypdf reader, then retry with a new stage_id.") from error

    manifest = validated["manifest"]
    source_path = resolve_local_path(str(manifest["source_pdf"]), require_exists=True)
    expected_pages = manifest["physical_pages"]
    source_before = hash_file(source_path)
    if source_before != manifest["source_sha256"]:
        raise ContractError("source_hash_mismatch", "Registered PDF bytes no longer match their manifest.")
    try:
        reader = PdfReader(str(source_path), strict=True)
        if reader.is_encrypted or len(reader.pages) != expected_pages:
            raise ContractError("pdf_page_mismatch", "PDF reader page count does not match the registered physical page count.")
        page_records: list[dict[str, Any]] = []
        blocks: list[dict[str, Any]] = []
        raw_pages: list[dict[str, Any]] = []
        for page_number, pdf_page in enumerate(reader.pages, start=1):
            text = pdf_page.extract_text() or ""
            warnings: list[str] = []
            image_status = _page_has_image(pdf_page)
            if image_status is True:
                warnings.append("image_region_present_unread");
            elif image_status is None:
                warnings.append("image_region_detection_unknown")
            if not text.strip():
                warnings.append("no_text_layer_content_detected")
            page_blocks: list[str] = []
            if text.strip():
                block_id = stable_block_id(str(manifest["input_identity"]), page_number, 1, "text")
                if any(item["block_id"] == block_id for item in blocks):
                    raise ContractError("block_id_collision", "Stable block id collision detected; no candidates were committed.")
                page_blocks.append(block_id)
                blocks.append({
                    "block_id": block_id,
                    "kind": "text",
                    "original_text": text,
                    "source_lang": request["source_lang"],
                    "read_order": 1,
                    "source": {
                        "file": str(source_path), "sha256": manifest["source_sha256"], "pdf_page": page_number,
                        "page_kind": "pdf", "locator": f"PDF page {page_number}, extracted text stream", "bbox": None,
                    },
                    "quality_status": "candidate_unreviewed",
                    "evidence_refs": [f"raw/pages/{page_number}"],
                })
            record = {"pdf_page": page_number, "text": text, "text_status": "extracted" if text.strip() else "empty", "warnings": warnings}
            raw_pages.append(record)
            page_records.append({"pdf_page": page_number, "block_ids": page_blocks, "text_status": record["text_status"], "warnings": warnings})
    except ContractError:
        raise
    except Exception as error:
        raise ContractError("pdf_text_extraction_failed", "The local PDF text reader could not extract this registered source.") from error
    source_after = hash_file(source_path)
    if source_before != source_after:
        raise ContractError("source_changed_during_extraction", "The registered PDF changed during text extraction.")

    try:
        component_version = importlib.metadata.version("pypdf")
    except importlib.metadata.PackageNotFoundError:
        component_version = "unknown"
    identity = str(manifest["input_identity"])
    candidates = {
        "schema_version": "1.0", "job_id": manifest["job_id"], "input_identity": identity,
        "standard_id": manifest["standard_id"], "edition": manifest["edition"],
        "source": {"file": str(source_path), "sha256": source_after, "physical_pages": expected_pages},
        "input_kind": request["input_kind"],
        "producer": {"kind": "text", "component": "pypdf", "component_version": component_version,
                     "execution_kind": "actual_local"},
        "pages": page_records, "blocks": blocks,
        "limitations": ["image_content_not_reconstructed", "complex_layout_not_reconstructed", "embedded_attachments_not_extracted_or_verified"],
        "review_status": "unreviewed", "source_complete": False,
    }
    raw = {
        "schema_version": "1.0", "job_id": manifest["job_id"], "input_identity": identity,
        "source_sha256": source_after,
        "extraction_method": {"component": "pypdf", "component_version": component_version, "kind": "text"},
        "attachment_handling": "not_extracted_or_verified",
        "pages": raw_pages,
    }
    inventory = _build_inventory(manifest, page_records, blocks)
    return {
        "raw/extraction.json": canonical_json(raw),
        "candidates.json": canonical_json(candidates),
        "inventory.json": canonical_json(inventory),
        "preview.md": _preview(candidates, page_records).encode("utf-8"),
    }


def run(request_path: Path) -> int:
    try:
        absolute_request = request_path if request_path.is_absolute() else Path.cwd() / request_path
        safe_request_path = resolve_local_path(str(absolute_request), require_exists=True)
        request = _request(safe_request_path)
        manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
        validated_manifest = validate_job_manifest(manifest_path)
        manifest = validated_manifest["manifest"]
        target = resolve_stage_directory(manifest, request["stage_id"])
        normalized_request = {**request, "manifest_path": str(manifest_path)}
        request_hash = request_sha256(normalized_request)
        if target.exists():
            _, hashes = verify_existing_stage(target, request_hash)
            return _response("complete", "idempotent", OUTPUT_FILES)
        inputs = artifact_inputs(manifest_path, validated_manifest)
        files = _extract(request, validated_manifest, request["stage_id"])
        verify_stage_inputs({"manifest_path": str(manifest_path), "manifest": manifest}, inputs)
        output_records = [{"path": name, "sha256": sha256_bytes(contents)} for name, contents in sorted(files.items())]
        record: dict[str, Any] = {
            "schema_version": "1.0", "stage_type": "source_text", "job_id": manifest["job_id"],
            "input_identity": manifest["input_identity"], "stage_id": request["stage_id"],
            "source_sha256": manifest["source_sha256"], "request_sha256": request_hash,
            "inputs": inputs, "status": "complete", "outputs": output_records,
        }
        record["manifest_sha256"] = stage_manifest_sha256(record)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.mkdir()
        try:
            for name, contents in files.items():
                write_new_file(target / name, contents)
            write_new_file(target / "stage-manifest.json", canonical_json(record))
        except OSError as error:
            raise ContractError("stage_commit_failed", "Stage commit was incomplete; retain it and retry with a new stage_id.") from error
        return _response("complete", "complete", OUTPUT_FILES)
    except ContractError as error:
        if error.code in {"pdf_text_reader_missing"}:
            status = "blocked"
        elif error.code in {"stage_commit_failed", "stage_conflict", "input_changed", "source_changed_during_extraction", "source_hash_mismatch", "policy_hash_mismatch"}:
            status = "conflict"
        elif error.code in {"pdf_text_extraction_failed", "pdf_page_mismatch"}:
            status = "blocked"
        else:
            status = "rejected"
        return _response(status, error.code, message=str(error))
    except (OSError, ValueError, KeyError, TypeError):
        return _response("rejected", "filesystem_or_manifest_error", message="Check that the registered manifest and local files are readable.")


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path, help="JSON source_text request")
    args = parser.parse_args(argv)
    return run(args.request)


if __name__ == "__main__":
    raise SystemExit(main())
