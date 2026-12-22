"""Compare traceable source candidates with an explicit inventory and emit review cards."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path, sha256_bytes, validate_job_manifest
from json_io import configure_utf8_output
from source_contract import (
    artifact_inputs,
    request_sha256,
    resolve_stage_directory,
    stage_manifest_sha256,
    validate_stage,
    verify_existing_stage,
    verify_stage_inputs,
    write_new_file,
)


EXIT_CODES = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}
DOMAINS = ("pages", "chapters", "normative_annexes", "tables", "figures", "references")
REQUEST_FIELDS = {"schema_version", "manifest_path", "stage_id", "candidate_stage_manifest_path", "expected_inventory_path"}
OPTIONAL_REQUEST_FIELDS = {"second_candidate_stage_manifest_path", "risk_map_path", "page_review_path", "page_review_sha256", "page_review_reviewer_id"}
OUTPUTS = ["coverage-report.json", "cards.json", "preview.md"]
NUMBER_RE = re.compile(r"(?<![\w.])[+-]?\d+(?:[.,]\d+)?(?:\s*[×x]\s*10\s*[⁻−-]?\s*\d+)?")
UNIT_RE = re.compile(r"(?<!\w)(?:°\s*[CF]|mm|cm|km|m|µm|μm|kg|g|mg|N|kN|Pa|kPa|MPa|GPa|V|mV|A|mA|s|min|h|Hz|%|ppm)(?!\w)", re.I)
HEADING_LINE_RE = re.compile(
    r"^\s*(?:(?:\d+(?:\.\d+)*[.)]?)\s+|(?:chapter|section)\s+\w+\s*[:.-]?\s*|(?:annex|appendix)\s+[A-Z0-9]+\s*[:.-]?\s*)(.+?)\s*$",
    re.I | re.M,
)


def _response(status: str, code: str, output_files: list[str] | None = None, message: str | None = None) -> int:
    import json

    print(json.dumps({"status": status, "code": code, "output_files": output_files or [],
                      "next_steps": [] if status == "complete" else [message or "Inspect the input and retry with a new stage_id."]},
                     ensure_ascii=False, sort_keys=True))
    return EXIT_CODES[status]


def _validate_request(path: Path) -> dict[str, Any]:
    value = load_json(path)
    keys = set(value)
    if not REQUEST_FIELDS <= keys or keys - REQUEST_FIELDS - OPTIONAL_REQUEST_FIELDS:
        raise ContractError("invalid_request_fields", "Request fields do not match source_review schema 1.0.")
    if value.get("schema_version") != "1.0":
        raise ContractError("unsupported_schema_version", "Request schema_version must be '1.0'.")
    for key in REQUEST_FIELDS - {"schema_version"}:
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ContractError("invalid_request", f"{key} must be a non-empty string.")
    page_keys = {"page_review_path", "page_review_sha256", "page_review_reviewer_id"}
    if keys & page_keys and not page_keys <= keys:
        raise ContractError("invalid_request_fields", "Page review path, hash and reviewer identity must be provided together.")
    if "page_review_sha256" in keys and not re.fullmatch(r"[0-9a-f]{64}", str(value["page_review_sha256"])):
        raise ContractError("invalid_request", "Page review hash must be SHA-256.")
    for key in OPTIONAL_REQUEST_FIELDS & keys:
        if not isinstance(value[key], str) or not value[key].strip():
            raise ContractError("invalid_request", f"{key} must be a non-empty string when present.")
    return value


def _same_origin(candidate: dict[str, Any], manifest: dict[str, Any], job: dict[str, Any]) -> None:
    if any(candidate.get(key) != manifest.get(key) for key in ("job_id", "input_identity")):
        raise ContractError("candidate_registration_mismatch", "Candidate stage does not belong to the registered source job.")
    if candidate.get("source", {}).get("sha256") != job.get("source_sha256"):
        raise ContractError("candidate_source_mismatch", "Candidate source SHA256 differs from the registered PDF.")
    if candidate.get("source", {}).get("physical_pages") != job.get("physical_pages"):
        raise ContractError("candidate_source_mismatch", "Candidate page count differs from the registered PDF.")
    candidate_file = candidate.get("source", {}).get("file")
    if not isinstance(candidate_file, str) or resolve_local_path(candidate_file, require_exists=True) != resolve_local_path(str(job.get("source_pdf")), require_exists=True):
        raise ContractError("candidate_source_mismatch", "Candidate source path differs from the registered PDF path.")
    if any(candidate.get(key) != job.get(key) for key in ("job_id", "input_identity", "standard_id", "edition")):
        raise ContractError("candidate_identity_mismatch", "Candidate standard, edition, or source identity differs from registration.")


def _validate_candidate(stage_manifest: Path, registration: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Path], dict[str, Any]]:
    validated = validate_stage(stage_manifest)
    stage = validated["manifest"]
    if stage.get("stage_type") not in {"source_text", "source_ocr", "source_revision"}:
        raise ContractError("wrong_candidate_stage", "Candidate predecessor must be source_text, source_ocr or source_revision.")
    # Revision stages are independently recomputed from their committed base
    # and confirmation evidence by source_contract.validate_stage. They must
    # not be routed through the OCR backend execution validator below.
    if stage.get("stage_type") == "source_revision":
        from source_revision import load_revision_stage

        validated = load_revision_stage(stage_manifest, allow_controlled_test=True)
        stage = validated["manifest"]
    outputs = validated["output_paths"]
    if "candidates.json" not in outputs or "inventory.json" not in outputs:
        raise ContractError("candidate_artifacts_missing", "Candidate stage must commit candidates.json and inventory.json.")
    candidates = load_json(outputs["candidates.json"])
    inventory = load_json(outputs["inventory.json"])
    _same_origin(candidates, stage, registration)
    _validate_candidate_inventory(inventory, candidates, registration)
    producer = candidates.get("producer")
    expected_kind = {"source_text": "text", "source_ocr": "ocr", "source_revision": "revision"}[stage["stage_type"]]
    if (not isinstance(producer, dict) or producer.get("kind") != expected_kind
            or producer.get("execution_kind") not in {"actual_local", "controlled_test"}
            or candidates.get("input_kind") not in {"synthetic", "user_provided"}):
        raise ContractError("candidate_producer_invalid", "Candidate producer metadata does not match its source stage.")
    allowed_components = {"text": {"pypdf", "controlled-test-worker"},
                          "ocr": {"rapidocr-onnxruntime", "controlled-test-worker"},
                          "revision": {"esa-source-revision"}}
    if (candidates.get("schema_version") != "1.0" or producer.get("component") not in allowed_components[expected_kind]
            or not isinstance(producer.get("component_version"), str) or not producer["component_version"].strip()):
        raise ContractError("candidate_schema_invalid", "Candidate schema or producer component metadata does not match schema 1.0.")
    if candidates["input_kind"] == "user_provided" and producer["execution_kind"] == "controlled_test":
        raise ContractError("controlled_test_forbidden", "Controlled candidate fixtures cannot be used for user-provided source inputs.")
    _validate_candidate_shape(candidates, registration)
    if stage.get("stage_type") == "source_ocr":
        _validate_ocr_execution(outputs, candidates, registration)
    for page in candidates["pages"]:
        image_path = page.get("image_path")
        image_sha = page.get("image_sha256")
        if expected_kind == "ocr" or image_path is not None or image_sha is not None:
            expected_path = f"pages/page-{page['pdf_page']:04d}.png"
            if (image_path != expected_path or not isinstance(image_sha, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", image_sha)
                    or image_path not in outputs or hash_file(outputs[image_path]) != image_sha):
                raise ContractError("candidate_page_image_invalid", "Candidate page image reference is missing, misplaced, or has a different SHA256.")
    return candidates, outputs, stage


def _validate_ocr_execution(outputs: dict[str, Path], candidate: dict[str, Any], job: dict[str, Any]) -> None:
    backend_path = outputs.get("backend-run.json")
    if backend_path is None:
        raise ContractError("candidate_execution_mismatch", "OCR candidate has no committed backend execution record.")
    backend = load_json(backend_path)
    producer = candidate["producer"]
    execution_kind = producer["execution_kind"]
    expected_backend = "controlled_test" if execution_kind == "controlled_test" else "rapidocr_onnxruntime"
    expected_component = "controlled-test-worker" if execution_kind == "controlled_test" else "rapidocr-onnxruntime"
    if (backend.get("schema_version") != "1.0" or backend.get("source_sha256") != job.get("source_sha256")
            or backend.get("execution_kind") != execution_kind or backend.get("backend_kind") != expected_backend
            or backend.get("component") != producer.get("component") or backend.get("component") != expected_component
            or backend.get("component_version") != producer.get("component_version")):
        raise ContractError("candidate_execution_mismatch", "OCR candidate producer metadata does not match its backend execution record.")
    output_hashes = backend.get("output_sha256")
    page_count = job.get("physical_pages")
    if not isinstance(output_hashes, dict) or not isinstance(page_count, int):
        raise ContractError("candidate_execution_mismatch", "OCR backend output hashes or registered page count are invalid.")
    required_outputs = ["raw/ocr.json", "candidates.json", "inventory.json",
                        *(f"pages/page-{page:04d}.png" for page in range(1, page_count + 1))]
    for name in required_outputs:
        path = outputs.get(name)
        if (path is None or not isinstance(output_hashes.get(name), str)
                or output_hashes[name] != hash_file(path)):
            raise ContractError("candidate_execution_mismatch", f"OCR backend execution hash does not match committed output {name}.")


def _validate_candidate_inventory(inventory: dict[str, Any], candidate: dict[str, Any], job: dict[str, Any]) -> None:
    domains = inventory.get("domains")
    if (inventory.get("schema_version") != "1.0" or not isinstance(domains, dict)
            or set(domains) != set(DOMAINS)):
        raise ContractError("candidate_inventory_schema_invalid", "Candidate inventory schema_version or six-domain structure is invalid.")
    if inventory.get("source_sha256") != job.get("source_sha256"):
        raise ContractError("candidate_inventory_mismatch", "Candidate inventory belongs to a different source SHA256.")
    page_count = job.get("physical_pages")
    if not isinstance(page_count, int) or isinstance(page_count, bool) or page_count < 1:
        raise ContractError("candidate_inventory_schema_invalid", "Registered physical page count is invalid.")
    for domain, record in domains.items():
        if (not isinstance(record, dict) or record.get("status") not in {"unknown", "candidate_scan_only"}
                or not isinstance(record.get("items"), list) or not record["items"]):
            raise ContractError("candidate_inventory_schema_invalid", f"Candidate inventory domain {domain} is invalid.")
        item_ids: set[str] = set()
        for item in record["items"]:
            if (not isinstance(item, dict) or not isinstance(item.get("item_id"), str)
                    or not re.fullmatch(r"I-[0-9a-f]{20}", item["item_id"]) or item["item_id"] in item_ids
                    or not isinstance(item.get("label"), str) or item.get("kind") != domain
                    or item.get("status") not in {"candidate", "unknown"} or not isinstance(item.get("evidence_refs"), list)):
                raise ContractError("candidate_inventory_schema_invalid", f"Candidate inventory item in {domain} is invalid.")
            item_ids.add(item["item_id"])
            source = item.get("source")
            if (not isinstance(source, dict) or source.get("file") != candidate.get("source", {}).get("file")
                    or source.get("sha256") != job.get("source_sha256")
                    or source.get("pdf_page") is not None and (not isinstance(source.get("pdf_page"), int)
                        or isinstance(source.get("pdf_page"), bool) or source["pdf_page"] not in range(1, page_count + 1))
                    or not isinstance(source.get("block_ids"), list)
                    or any(not isinstance(block_id, str) or not re.fullmatch(r"B-[0-9a-f]{20}", block_id)
                           for block_id in source["block_ids"])):
                raise ContractError("candidate_inventory_schema_invalid", f"Candidate inventory location in {domain} is invalid.")


def _validate_candidate_shape(candidate: dict[str, Any], job: dict[str, Any]) -> None:
    page_count = job.get("physical_pages")
    pages = candidate.get("pages")
    blocks = candidate.get("blocks")
    if (not isinstance(page_count, int) or not isinstance(pages, list) or not isinstance(blocks, list)
            or candidate.get("review_status") != "unreviewed" or candidate.get("source_complete") is not False
            or not isinstance(candidate.get("limitations"), list)):
        raise ContractError("candidate_shape_invalid", "Candidate pages and blocks must be present arrays.")
    source = candidate.get("source")
    if (not isinstance(source, dict) or source.get("sha256") != job.get("source_sha256")
            or source.get("physical_pages") != page_count or not isinstance(source.get("file"), str)):
        raise ContractError("candidate_schema_invalid", "Candidate source identity is incomplete or differs from registration.")
    page_numbers = [page.get("pdf_page") for page in pages if isinstance(page, dict)]
    if (len(page_numbers) != len(pages) or len(page_numbers) != len(set(page_numbers))
            or any(not isinstance(number, int) or isinstance(number, bool) or number not in range(1, page_count + 1) for number in page_numbers)):
        raise ContractError("candidate_pages_invalid", "Candidate package pages must be unique registered physical page numbers.")
    block_ids: set[str] = set()
    if any(not isinstance(page.get("block_ids"), list) or any(not isinstance(block_id, str) for block_id in page.get("block_ids", []))
           or page.get("text_status") not in {"extracted", "empty", "ocr_candidate", "low_confidence", "failed"}
           or not isinstance(page.get("warnings"), list) or any(not isinstance(warning, str) for warning in page.get("warnings", []))
           for page in pages):
        raise ContractError("candidate_page_invalid", "Candidate page status and block id list must match the source candidate schema.")
    for block in blocks:
        if (not isinstance(block, dict) or not isinstance(block.get("block_id"), str)
                or not re.fullmatch(r"B-[0-9a-f]{20}", block["block_id"]) or block["block_id"] in block_ids
                or not isinstance(block.get("read_order"), int) or isinstance(block.get("read_order"), bool) or block["read_order"] < 1
                or block.get("kind") != "text" or not isinstance(block.get("source_lang"), str)
                or block.get("quality_status") not in {"candidate_unreviewed", "low_confidence_candidate_unreviewed"}
                or not isinstance(block.get("evidence_refs"), list)
                or any(not isinstance(ref, str) for ref in block.get("evidence_refs", []))):
            raise ContractError("candidate_block_identity_invalid", "Candidate blocks must have unique stable block ids.")
        block_ids.add(block["block_id"])
        source = block.get("source")
        if (not isinstance(source, dict) or source.get("sha256") != job.get("source_sha256")
                or not isinstance(source.get("pdf_page"), int) or isinstance(source.get("pdf_page"), bool)
                or source.get("pdf_page") not in range(1, page_count + 1)
                or source.get("page_kind") != "pdf" or not isinstance(source.get("locator"), str)
                or source.get("file") != candidate.get("source", {}).get("file")
                or "bbox" not in source
                or source.get("bbox") is not None and (not isinstance(source.get("bbox"), list) or len(source["bbox"]) != 4
                    or any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in source["bbox"]))):
            raise ContractError("candidate_block_location_invalid", "Every candidate block must locate to this source and a known physical page.")
        if not isinstance(block.get("original_text"), str) or not block["original_text"]:
            raise ContractError("candidate_block_text_invalid", "Candidate block text must be non-empty source text.")
    if any(block_id not in block_ids for page in pages for block_id in page.get("block_ids", [])):
        raise ContractError("candidate_page_block_mismatch", "Candidate page references a missing block.")
    for page in pages:
        orders = [block["read_order"] for block in blocks if block["source"]["pdf_page"] == page["pdf_page"]]
        if len(orders) != len(set(orders)):
            raise ContractError("candidate_read_order_ambiguous", "Candidate reading order must be unique within each physical page.")
        expected_block_ids = {block["block_id"] for block in blocks if block["source"]["pdf_page"] == page["pdf_page"]}
        if set(page["block_ids"]) != expected_block_ids:
            raise ContractError("candidate_page_block_mismatch", "Candidate page block list does not match the located blocks.")


def _inventory(value: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    if (value.get("schema_version") != "1.0" or value.get("source_sha256") != job.get("source_sha256")
            or any(value.get(key) != job.get(key) for key in ("job_id", "input_identity", "standard_id", "edition"))):
        raise ContractError("expected_inventory_source_mismatch", "Expected inventory schema or source SHA256 is invalid.")
    domains = value.get("domains")
    if not isinstance(domains, dict) or set(domains) - set(DOMAINS):
        raise ContractError("expected_inventory_invalid", "Expected inventory domains are invalid.")
    seen: set[str] = set()
    for domain, record in domains.items():
        if not isinstance(record, dict) or record.get("status") not in {"candidate", "unknown", "empty"} or not isinstance(record.get("items"), list):
            raise ContractError("expected_inventory_invalid", f"Expected inventory domain {domain} is malformed.")
        if record["status"] == "empty" and record["items"]:
            raise ContractError("expected_inventory_invalid", f"Explicitly empty domain {domain} cannot contain items.")
        for item in record["items"]:
            if (not isinstance(item, dict) or not isinstance(item.get("item_id"), str)
                    or not re.fullmatch(r"I-[0-9a-f]{20}", item["item_id"]) or item["item_id"] in seen):
                raise ContractError("expected_inventory_item_invalid", "Expected inventory items must have unique stable item ids.")
            seen.add(item["item_id"])
            if item.get("kind") != domain or item.get("status") not in {"candidate", "unknown"}:
                raise ContractError("expected_inventory_item_invalid", "Expected inventory item domain or status is invalid.")
            source = item.get("source")
            if not isinstance(source, dict) or source.get("sha256") != job.get("source_sha256"):
                raise ContractError("expected_inventory_source_mismatch", "Expected inventory item source SHA256 is invalid.")
            page = source.get("pdf_page")
            spans = source.get("spans")
            if page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 1 or page > job["physical_pages"]):
                raise ContractError("expected_inventory_location_invalid", "Expected inventory item names an unknown physical page.")
            if spans is not None and (not isinstance(spans, list) or not spans):
                raise ContractError("expected_inventory_location_invalid", "Cross-page spans must be a non-empty list.")
            for span in spans or []:
                if (not isinstance(span, dict) or not isinstance(span.get("pdf_page"), int)
                        or isinstance(span["pdf_page"], bool) or span["pdf_page"] not in range(1, job["physical_pages"] + 1)):
                    raise ContractError("expected_inventory_location_invalid", "Expected inventory span names an unknown physical page.")
            for block_id in source.get("block_ids", []):
                if not isinstance(block_id, str) or not re.fullmatch(r"B-[0-9a-f]{20}", block_id):
                    raise ContractError("expected_inventory_location_invalid", "Expected inventory block id is invalid.")
            for span in spans or []:
                if any(not isinstance(block_id, str) or not re.fullmatch(r"B-[0-9a-f]{20}", block_id) for block_id in span.get("block_ids", [])):
                    raise ContractError("expected_inventory_location_invalid", "Expected inventory span block id is invalid.")
    return domains


def _locations(item: dict[str, Any]) -> list[dict[str, Any]]:
    source = item.get("source", {})
    spans = source.get("spans")
    if isinstance(spans, list):
        return [span for span in spans if isinstance(span, dict)]
    return [source]


def _item_present(item: dict[str, Any], candidate: dict[str, Any], blocks_by_page: dict[int, list[dict[str, Any]]]) -> tuple[bool | None, list[int], list[str]]:
    source = item["source"]
    locations = _locations(item)
    target_pages = [loc["pdf_page"] for loc in locations if isinstance(loc.get("pdf_page"), int)]
    if not target_pages:
        return None, [], []
    block_ids = {block_id for loc in locations for block_id in loc.get("block_ids", []) if isinstance(block_id, str)}
    actual_ids = {block["block_id"] for page in target_pages for block in blocks_by_page.get(page, [])}
    if block_ids:
        matched_by_location = [set(loc.get("block_ids", [])) & {block["block_id"] for block in blocks_by_page.get(loc["pdf_page"], [])}
                               for loc in locations if isinstance(loc.get("pdf_page"), int) and loc.get("block_ids")]
        located_ids = sorted(block_ids & actual_ids)
        label = str(item.get("label", "")).casefold().strip()
        if not located_ids or any(not matched for matched in matched_by_location):
            return False, target_pages, []
        if label and item.get("kind") != "pages":
            located_text = "\n".join(block["original_text"] for page in target_pages for block in blocks_by_page.get(page, [])
                                       if block["block_id"] in located_ids).casefold()
            return label in located_text, target_pages, located_ids
        return True, target_pages, located_ids
    if len(locations) > 1:
        # Page-only spans do not identify which text belongs to the cross-page object.
        if any(not location.get("block_ids") for location in locations):
            return None, target_pages, []
        # A cross-page object is only evidenced when every declared physical span has candidate text.
        if any(not blocks_by_page.get(location["pdf_page"]) for location in locations if isinstance(location.get("pdf_page"), int)):
            return False, target_pages, []
    label = str(item.get("label", "")).casefold().strip()
    if item.get("kind") == "pages":
        return all(any(page["pdf_page"] == number for page in candidate["pages"]) for number in target_pages), target_pages, []
    if not label:
        return None, target_pages, []
    matches = [block for number in target_pages for block in blocks_by_page.get(number, []) if label in block["original_text"].casefold()]
    return (bool(matches), target_pages, [block["block_id"] for block in matches])


def _heading_sequence(text: str) -> list[str]:
    return [match.group(1).casefold().strip() for match in HEADING_LINE_RE.finditer(text)]


def _card(identity: list[Any], category: str, reason: str, *, job: dict[str, Any], pages: list[int], blocks: list[str],
          expected: Any = None, actual: Any = None, risk: str = "unknown", evidence: list[str] | None = None,
          status: str = "open", action: str = "Review the cited physical pages against the original PDF.") -> dict[str, Any]:
    card_id = "C-" + hashlib.sha256(canonical_json([job["input_identity"], identity, category])).hexdigest()[:20]
    return {"card_id": card_id, "category": category, "status": status, "risk_tier": risk, "reason": reason,
            "standard_id": job["standard_id"], "edition": job["edition"], "source_sha256": job["source_sha256"],
            "source_locations": [{"pdf_page": page, "block_ids": blocks} for page in pages],
            "expected_location": expected, "actual_location": actual,
            "affected_block_ids": blocks, "evidence_refs": evidence or [], "next_action": action}


def _risk_map(value: dict[str, Any] | None, job: dict[str, Any], known_blocks: set[str]) -> tuple[dict[str, str], set[str]]:
    if value is None:
        return {}, set()
    if (value.get("schema_version") != "1.0" or value.get("source_sha256") != job["source_sha256"]
            or not isinstance(value.get("blocks"), list)):
        raise ContractError("risk_map_invalid", "Risk map schema_version, source SHA256, or blocks array is invalid.")
    tiers: dict[str, str] = {}
    conflicts: set[str] = set()
    priority = {"unknown": 0, "ordinary": 1, "engineering": 2, "safety_critical": 3}
    for item in value["blocks"]:
        if (not isinstance(item, dict) or not isinstance(item.get("block_id"), str)
                or item.get("risk_tier") not in {"ordinary", "safety_critical", "engineering", "unknown"}
                or not isinstance(item.get("rationale"), str) or not item["rationale"].strip()):
            raise ContractError("risk_map_invalid", "Risk map entries require block_id, a supported risk_tier, and non-empty rationale.")
        block_id = item["block_id"]
        if block_id not in known_blocks:
            conflicts.add(block_id)
        if block_id in tiers and tiers[block_id] != item["risk_tier"]:
            conflicts.add(block_id)
            if priority[item["risk_tier"]] > priority[tiers[block_id]]:
                tiers[block_id] = item["risk_tier"]
        else:
            tiers[block_id] = item["risk_tier"]
    return tiers, conflicts


def _compare_candidates(first: dict[str, Any], second: dict[str, Any], job: dict[str, Any], cards: list[dict[str, Any]], risks: dict[str, str]) -> None:
    page_sets = [{page["pdf_page"] for page in candidate["pages"]} for candidate in (first, second)]
    for candidate_index, candidate in enumerate((first, second), start=1):
        for page in candidate["pages"]:
            if page.get("text_status") in {"empty", "low_confidence", "failed"}:
                cards.append(_card(["candidate-page-state", candidate_index, page["pdf_page"], page.get("text_status")],
                                   "candidate_page_evidence_unavailable", f"Candidate {candidate_index} page state is {page.get('text_status')}.",
                                   job=job, pages=[page["pdf_page"]], blocks=page.get("block_ids", []),
                                   evidence=[f"candidate-{candidate_index}-page:{page['pdf_page']}", *page.get("warnings", [])],
                                   action="Review the unavailable candidate page against the original PDF."))
    for missing in sorted(page_sets[0] ^ page_sets[1]):
        cards.append(_card(["candidate-page", missing], "candidate_page_missing", "A candidate has no record for this physical page.", job=job,
                           pages=[missing], blocks=[], expected={"pdf_page": missing}, actual=None,
                           evidence=[f"candidate-page:{missing}"], action="Inspect this physical page in the original PDF."))
    blocks_a: dict[tuple[int, int], list[dict[str, Any]]] = {}
    blocks_b: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for target, candidate in ((blocks_a, first), (blocks_b, second)):
        for block in candidate["blocks"]:
            source = block["source"]
            target.setdefault((source["pdf_page"], block["read_order"]), []).append(block)
    for page in sorted(page_sets[0] & page_sets[1]):
        page_a = sorted((block for block in first["blocks"] if block["source"]["pdf_page"] == page), key=lambda block: block["read_order"])
        page_b = sorted((block for block in second["blocks"] if block["source"]["pdf_page"] == page), key=lambda block: block["read_order"])
        keys_a = {key for key in blocks_a if key[0] == page}
        keys_b = {key for key in blocks_b if key[0] == page}
        if len(page_a) != len(page_b) or keys_a != keys_b:
            ids_a = [block["block_id"] for block in page_a]
            ids_b = [block["block_id"] for block in page_b]
            left = "\n".join(block["original_text"] for block in page_a)
            right = "\n".join(block["original_text"] for block in page_b)
            cards.append(_card(["candidate-alignment", page, ids_a, ids_b], "candidate_alignment_unknown",
                               "Candidates use different block segmentation or reading-order positions on this physical page; page text was compared while block alignment remains unknown.",
                               job=job, pages=[page], blocks=[*ids_a, *ids_b],
                               expected={"candidate_a_blocks": ids_a, "candidate_a_text": left},
                               actual={"candidate_b_blocks": ids_b, "candidate_b_text": right}, risk="unknown",
                               evidence=[*[f"candidate-block:{block_id}" for block_id in ids_a], *[f"candidate-block:{block_id}" for block_id in ids_b]],
                               action="Align the page excerpts and block segmentation against the original physical page."))
            if left != right:
                page_categories: list[str] = []
                if NUMBER_RE.findall(left) != NUMBER_RE.findall(right):
                    page_categories.append("numeric_difference")
                if UNIT_RE.findall(left) != UNIT_RE.findall(right):
                    page_categories.append("unit_difference")
                if re.findall(r"(?<!\w)[−–—-]\s*\d", left) != re.findall(r"(?<!\w)[−–—-]\s*\d", right):
                    page_categories.append("minus_sign_difference")
                if _heading_sequence(left) != _heading_sequence(right):
                    page_categories.append("heading_order_difference")
                if not page_categories:
                    page_categories.append("text_difference_unclassified")
                for category in page_categories:
                    cards.append(_card(["candidate-page-diff", page, ids_a, ids_b, category], category,
                                       "Page-level candidate text differs; block positions are uncertain and no conversion or engineering judgement was applied.",
                                       job=job, pages=[page], blocks=[*ids_a, *ids_b],
                                       expected={"candidate_a_text": left}, actual={"candidate_b_text": right},
                                       evidence=[*[f"candidate-block:{block_id}" for block_id in ids_a], *[f"candidate-block:{block_id}" for block_id in ids_b]],
                                       action="Review both full-page excerpts against the original physical page."))
            continue
        for key in sorted(keys_a ^ keys_b):
            block = (blocks_a.get(key) or blocks_b.get(key) or [])[0]
            cards.append(_card(["candidate-block", page, key[1]], "candidate_block_missing", "A candidate block has no corresponding block at this physical page and reading order.",
                               job=job, pages=[page], blocks=[block["block_id"]], actual={"pdf_page": page, "read_order": key[1]},
                               risk=risks.get(block["block_id"], "unknown"), evidence=[f"candidate-block:{block['block_id']}"],
                               action="Compare both candidate excerpts with the original page."))
        for key in sorted(keys_a & keys_b):
            a = blocks_a[key][0]
            b = blocks_b[key][0]
            left = a["original_text"]
            right = b["original_text"]
            if left == right:
                continue
            categories: list[str] = []
            if NUMBER_RE.findall(left) != NUMBER_RE.findall(right):
                categories.append("numeric_difference")
            if UNIT_RE.findall(left) != UNIT_RE.findall(right):
                categories.append("unit_difference")
            if re.findall(r"(?<!\w)[−–—-]\s*\d", left) != re.findall(r"(?<!\w)[−–—-]\s*\d", right):
                categories.append("minus_sign_difference")
            if _heading_sequence(left) != _heading_sequence(right):
                categories.append("heading_order_difference")
            if not categories:
                categories.append("text_difference_unclassified")
            evidence = [f"candidate-block:{a['block_id']}", f"candidate-block:{b['block_id']}"]
            for category in categories:
                cards.append(_card(["candidate-diff", page, key[1], a["block_id"], b["block_id"], category], category,
                                   "Candidate text differs at the same physical page and reading-order position; no conversion or engineering judgement was applied.",
                                   job=job, pages=[page], blocks=[a["block_id"], b["block_id"]],
                                   expected={"candidate_a": a["source"], "candidate_b": b["source"]},
                                   actual={"candidate_a_text": left, "candidate_b_text": right},
                                   risk="unknown" if risks.get(a["block_id"], "unknown") != risks.get(b["block_id"], "unknown") else risks.get(a["block_id"], "unknown"),
                                   evidence=evidence, action="Review both raw excerpts against the original physical page."))


def _confirmed_table_cells(report_path: Path, current_ids: set[str], *, include_ancestors: bool) -> tuple[set[str], set[str]]:
    """Identify surviving table cells in the already validated revision chain."""
    confirmed: set[str] = set()
    split_cells: set[str] = set()
    surviving_ids = current_ids
    while surviving_ids:
        report = load_json(report_path)
        for entry in report["corrections"]:
            block_id = entry["new_block_id"]
            if entry.get("table_cell") is not None and block_id in surviving_ids:
                confirmed.add(block_id)
                if entry.get("table_cell_slice") is not None:
                    split_cells.add(block_id)
        if not include_ancestors or report["base_producer"]["kind"] != "revision":
            break
        surviving_ids = surviving_ids.intersection(entry["block_id"] for entry in report["retained_blocks"])
        report_path = Path(report["base_stage_manifest_path"]).with_name("revision-report.json")
    return confirmed, split_cells


def _review(request: dict[str, Any], request_path: Path, registration: dict[str, Any], job: dict[str, Any],
            request_hash: str, *, include_ancestor_cells: bool = True) -> tuple[Path, dict[str, bytes], list[dict[str, str]]]:
    manifest_path = Path(request["manifest_path"])
    primary_manifest_path = resolve_local_path(request["candidate_stage_manifest_path"], require_exists=True)
    first, first_outputs, _ = _validate_candidate(primary_manifest_path, job)
    expected_path = resolve_local_path(request["expected_inventory_path"], require_exists=True)
    expected_obj = load_json(expected_path)
    domains = _inventory(expected_obj, job)
    second: dict[str, Any] | None = None
    second_outputs: dict[str, Path] = {}
    if "second_candidate_stage_manifest_path" in request:
        second_path = resolve_local_path(request["second_candidate_stage_manifest_path"], require_exists=True)
        second, second_outputs, _ = _validate_candidate(second_path, job)
        if first.get("input_kind") != second.get("input_kind"):
            raise ContractError("candidate_input_kind_mismatch", "Candidate packages for one source review must use the same input_kind.")
        if (first.get("input_kind") == "user_provided"
                and any(candidate.get("producer", {}).get("execution_kind") == "controlled_test" for candidate in (first, second))):
            raise ContractError("controlled_test_forbidden", "A user-provided source review cannot include any controlled_test candidate context.")
    risk_path: Path | None = None
    risk_obj: dict[str, Any] | None = None
    if "risk_map_path" in request:
        risk_path = resolve_local_path(request["risk_map_path"], require_exists=True)
        risk_obj = load_json(risk_path)

    known_ids = {block["block_id"] for candidate in (first, second) if candidate for block in candidate["blocks"]}
    risks, risk_conflicts = _risk_map(risk_obj, job, known_ids)

    def item_risk(item: dict[str, Any]) -> str:
        ids = {block_id for location in _locations(item) for block_id in location.get("block_ids", []) if isinstance(block_id, str)}
        values = {risks.get(block_id, "unknown") for block_id in ids}
        return next(iter(values)) if len(values) == 1 else "unknown"

    cards: list[dict[str, Any]] = []
    blocks_by_page: dict[int, list[dict[str, Any]]] = {}
    for block in first["blocks"]:
        blocks_by_page.setdefault(block["source"]["pdf_page"], []).append(block)
    page_records = {page["pdf_page"]: page for page in first["pages"]}
    missing_pages = sorted(set(range(1, job["physical_pages"] + 1)) - set(page_records))
    for page_no in missing_pages:
        cards.append(_card(["missing-candidate-page", page_no], "candidate_page_missing",
                           "The candidate package has no page record for this registered physical page; global source coverage is uncertain.",
                           job=job, pages=[page_no], blocks=[], expected={"pdf_page": page_no}, actual=None,
                           evidence=[f"registered-physical-page:{page_no}"],
                           action="Re-extract or inspect this physical page before downstream processing."))
    for page_no, page in page_records.items():
        if page.get("text_status") in {"empty", "low_confidence", "failed"} or (page.get("text_status") in {"extracted", "ocr_candidate"} and not page.get("block_ids")):
            cards.append(_card(["candidate-page-state", page_no, page.get("text_status")], "page_evidence_unavailable",
                               f"Candidate page state is {page.get('text_status')}; this page cannot count as covered evidence.",
                               job=job, pages=[page_no], blocks=page.get("block_ids", []), risk="unknown",
                               evidence=[f"candidate-page:{page_no}", *page.get("warnings", [])],
                               action="Review the source page and resolve the missing or low-confidence evidence."))
        if "image_region_present_unread" in page.get("warnings", []):
            cards.append(_card(["image-region-unread", page_no], "image_region_unread",
                               "This physical page contains an image region that the text candidate did not extract; its content remains unknown.",
                               job=job, pages=[page_no], blocks=page.get("block_ids", []), risk="unknown",
                               evidence=[f"candidate-page:{page_no}", "image_region_present_unread"],
                               action="Inspect the page image and account for the unread region before relying on complete source coverage."))
        if "image_region_detection_unknown" in page.get("warnings", []):
            cards.append(_card(["image-region-detection-unknown", page_no], "image_detection_unknown",
                               "Image-region detection is unknown for this physical page; this does not assert that an image region was found.",
                               job=job, pages=[page_no], blocks=page.get("block_ids", []), risk="unknown",
                               evidence=[f"candidate-page:{page_no}", "image_region_detection_unknown"],
                               action="Resolve image-region detection for this page before relying on complete source coverage."))
    page_numbers = set(page_records)
    for domain in DOMAINS:
        if domain not in domains:
            cards.append(_card(["inventory-domain", domain], "inventory_domain_unknown",
                               f"Expected inventory domain {domain} was not supplied; coverage remains unknown.", job=job,
                               pages=[], blocks=[], evidence=[f"expected-inventory-domain:{domain}"],
                               action="Provide a reviewed expected inventory for this domain."))
            continue
        record = domains[domain]
        if record["status"] == "empty" and not record["items"]:
            cards.append(_card(["empty-scope", domain], "empty_scope_notice",
                               f"The supplied {domain} scope is explicitly empty; this does not establish source completeness.",
                               job=job, pages=[], blocks=[], evidence=[f"expected-inventory-domain:{domain}"], status="notice",
                               action="Keep this explicit scope for downstream machine validation; expand it if the inventory changes."))
        elif record["status"] == "unknown":
            cards.append(_card(["inventory-unknown", domain], "inventory_domain_unknown",
                               f"Expected inventory domain {domain} is marked unknown.", job=job, pages=[], blocks=[],
                               evidence=[f"expected-inventory-domain:{domain}"], action="Resolve the inventory domain before relying on its coverage."))
        elif record["status"] == "candidate" and not record["items"]:
            cards.append(_card(["unmarked-empty-domain", domain], "inventory_domain_unknown",
                               f"Expected inventory domain {domain} has no items but is not explicitly marked empty.", job=job,
                               pages=[], blocks=[], evidence=[f"expected-inventory-domain:{domain}"],
                               action="Provide candidate items, mark the reviewed scope explicitly empty, or leave the domain unknown."))
        for item in record["items"]:
            if item["status"] == "unknown":
                locations = _locations(item)
                pages = [loc["pdf_page"] for loc in locations if isinstance(loc.get("pdf_page"), int)]
                cards.append(_card(["unknown-inventory-item", item["item_id"]], "inventory_item_unknown",
                                   f"Expected item {item.get('label', item['item_id'])} has unresolved inventory status.", job=job,
                                   pages=pages, blocks=[], expected={"label": item.get("label"), "source": item["source"]},
                                   risk=item_risk(item), evidence=item.get("evidence_refs", [])))
                continue
            present, pages, matched_ids = _item_present(item, first, blocks_by_page)
            if not pages or any(number not in page_numbers for number in pages):
                cards.append(_card(["expected-location", item["item_id"]], "expected_location_unknown",
                                   "Expected item has no valid physical page location in the candidate package.", job=job,
                                   pages=pages, blocks=matched_ids, expected={"label": item.get("label"), "source": item["source"]},
                                   risk=item_risk(item), evidence=item.get("evidence_refs", [])))
            elif present is False:
                cards.append(_card(["missing-item", item["item_id"]], "missing_expected_item",
                                   f"Expected {domain} item {item.get('label', item['item_id'])} is not evidenced at its declared physical location.",
                                   job=job, pages=pages, blocks=matched_ids, expected={"label": item.get("label"), "source": item["source"]},
                                   actual={"pages_present": [number for number in pages if number in page_numbers]},
                                   risk=item_risk(item), evidence=item.get("evidence_refs", []), action="Inspect the cited page and add or correct the candidate evidence."))
            elif present is None:
                cards.append(_card(["unalignable-item", item["item_id"]], "expected_item_alignment_unknown",
                                   "Expected item cannot be aligned reliably to candidate text or location.", job=job,
                                   pages=pages, blocks=matched_ids, expected={"label": item.get("label"), "source": item["source"]},
                                   risk=item_risk(item), evidence=item.get("evidence_refs", [])))
    candidate_inventory = load_json(first_outputs["inventory.json"])
    # The validated revision report identifies confirmed cells. Numeric cell
    # values can resemble numbered headings to the generic OCR inventory.
    confirmed_cell_ids: set[str] = set()
    split_cell_ids: set[str] = set()
    if first.get("producer", {}).get("kind") == "revision":
        confirmed_cell_ids, split_cell_ids = _confirmed_table_cells(
            first_outputs["revision-report.json"], {block["block_id"] for block in first["blocks"]},
            include_ancestors=include_ancestor_cells,
        )
    for domain in DOMAINS:
        expected_record = domains.get(domain, {})
        expected_items = [item for item in expected_record.get("items", []) if item.get("status") == "candidate"]
        observed_record = candidate_inventory["domains"][domain]
        for item in observed_record["items"]:
            if item.get("status") != "candidate":
                continue
            source = item["source"]
            page = source.get("pdf_page")
            block_ids = [block_id for block_id in source.get("block_ids", []) if isinstance(block_id, str)]
            if domain == "chapters" and block_ids:
                if set(block_ids) <= split_cell_ids:
                    continue
                if (set(block_ids) <= confirmed_cell_ids
                        and re.fullmatch(r"\d+\s+\d+/\d+", str(item.get("label", "")).strip())):
                    continue
            if not isinstance(page, int):
                cards.append(_card(["observed-item-location-unknown", domain, item["item_id"]], "observed_item_location_unknown",
                                   "A detected candidate inventory item has no physical page location.", job=job,
                                   pages=[], blocks=block_ids, actual={"label": item.get("label"), "source": source}, risk=item_risk(item),
                                   evidence=item.get("evidence_refs", []),
                                   action="Locate this candidate item on a registered physical page."))
                continue
            covered = False
            relevant_expected = expected_items
            identity_ambiguous = False
            if domain != "pages":
                physical_scope_items = [expected_item for expected_item in expected_items
                                        if any(location.get("pdf_page") == page
                                               and (not location.get("block_ids") or not block_ids
                                                    or bool(set(location.get("block_ids", [])) & set(block_ids)))
                                               for location in _locations(expected_item))]
                label = re.sub(r"\s+", " ", str(item.get("label", "")).casefold()).strip()
                identity_matches = [expected_item for expected_item in expected_items
                                    if expected_item.get("item_id") == item.get("item_id")
                                    or label and re.sub(r"\s+", " ", str(expected_item.get("label", "")).casefold()).strip() == label]
                identity_ambiguous = len(identity_matches) > 1 or (not identity_matches and bool(physical_scope_items))
                relevant_expected = identity_matches if len(identity_matches) == 1 else []
            for expected_item in relevant_expected:
                for expected_location in _locations(expected_item):
                    if expected_location.get("pdf_page") != page:
                        continue
                    expected_blocks = {block_id for block_id in expected_location.get("block_ids", []) if isinstance(block_id, str)}
                    if not expected_blocks or not block_ids or expected_blocks.intersection(block_ids):
                        covered = True
                        break
                if covered:
                    break
            if not covered:
                category = "observed_item_scope_unknown" if identity_ambiguous else "observed_item_out_of_scope"
                reason = (f"Candidate inventory discovered {domain} item {item.get('label', item['item_id'])}, but it cannot be uniquely matched to an expected item identity."
                          if identity_ambiguous else
                          f"Candidate inventory discovered {domain} item {item.get('label', item['item_id'])} outside the supplied expected scope.")
                cards.append(_card(["observed-item-out-of-scope", domain, item["item_id"]], category, reason,
                                   job=job, pages=[page], blocks=block_ids,
                                   expected={"domain": domain, "items": [entry.get("item_id") for entry in expected_items]},
                                   actual={"item_id": item["item_id"], "label": item.get("label"), "source": source}, risk=item_risk(item),
                                   evidence=item.get("evidence_refs", []),
                                   action="Review this discovered candidate item and include or resolve its source scope."))
    for block_id in sorted(risk_conflicts):
        known_locations = [block["source"]["pdf_page"] for candidate in (first, second) if candidate
                           for block in candidate["blocks"] if block["block_id"] == block_id]
        cards.append(_card(["risk-map-conflict", block_id], "risk_map_conflict", "Risk map has conflicting or out-of-scope labels for this block.",
                           job=job, pages=sorted(set(known_locations)), blocks=[block_id], evidence=[f"risk-map-block:{block_id}"],
                           action="Resolve the risk mapping against the source before routing this block."))
    if second is not None:
        _compare_candidates(first, second, job, cards, risks)
    page_review_report: dict[str, Any] | None = None
    page_review_inputs: list[dict[str, str]] = []
    if "page_review_path" in request:
        from source_page_review import validate_page_review
        page_review_report, page_review_inputs = validate_page_review(
            resolve_local_path(request["page_review_path"], require_exists=True),
            request["page_review_sha256"], request["page_review_reviewer_id"],
            first, primary_manifest_path, first_outputs, cards, job)
        resolved_pages = set(page_review_report["resolved_pages"])
        for card in cards:
            locations = card["source_locations"]
            if (card["category"] == "page_evidence_unavailable" and card["status"] == "open"
                    and len(locations) == 1 and locations[0]["pdf_page"] in resolved_pages):
                card.update(category="agent_page_review_notice", status="notice",
                    reason="Attributed agent comparison resolved the OCR confidence signal; source and engineering approval remain open.",
                    next_action="Retain editorial overlays and independent engineering review; this is not human signoff.")
                card["evidence_refs"].append("agent-page-review:sha256=" + request["page_review_sha256"])
    cards.sort(key=lambda card: card["card_id"])
    if len({card["card_id"] for card in cards}) != len(cards):
        raise ContractError("card_id_collision", "Stable review card id collision detected; no review was committed.")
    report = {"schema_version": "1.0", "stage_type": "source_review", "job_id": job["job_id"],
              "input_identity": job["input_identity"], "standard_id": job["standard_id"], "edition": job["edition"],
              "source_sha256": job["source_sha256"], "candidate_stage_ids": [
                  load_json(primary_manifest_path)["stage_id"],
                  *([load_json(resolve_local_path(request["second_candidate_stage_manifest_path"], require_exists=True))["stage_id"]] if second is not None else []),
              ], "coverage": {domain: {"expected_status": domains.get(domain, {}).get("status", "unknown"),
                                       "expected_items": len(domains.get(domain, {}).get("items", []))}
                              for domain in DOMAINS},
              "open_card_count": sum(card["status"] == "open" for card in cards),
              "notice_count": sum(card["status"] == "notice" for card in cards),
              "review_complete": False, "human_review_status": "unreviewed"}
    card_doc = {"schema_version": "1.0", "job_id": job["job_id"], "input_identity": job["input_identity"],
                "standard_id": job["standard_id"], "edition": job["edition"], "source_sha256": job["source_sha256"], "cards": cards}
    preview = ["# Source coverage and difference review", "", "> Machine findings only — source completeness and human review remain open.", ""]
    for card in cards:
        page_labels = ", ".join(str(item["pdf_page"]) for item in card["source_locations"] if item["pdf_page"] is not None) or "unknown"
        preview.extend([f"## {card['category']} · {card['card_id']}", "", f"Status: {card['status']} · Risk: {card['risk_tier']} · Page(s): {page_labels}",
                        "", card["reason"], "", f"Evidence: {', '.join(card['evidence_refs']) or 'none'}", "", f"Next: {card['next_action']}", ""])
    if not cards:
        preview.extend(["No machine-detected discrepancy was found in the supplied scope. This does not establish complete source coverage.", ""])
    expected_hash = hash_file(expected_path)
    inputs = artifact_inputs(manifest_path, registration) + [
        {"role": "candidate_stage_manifest", "path": str(primary_manifest_path), "sha256": hash_file(primary_manifest_path)},
        {"role": "expected_inventory", "path": str(expected_path), "sha256": expected_hash},
    ]
    for role, stage_outputs in (("candidate", first_outputs), ("second_candidate", second_outputs)):
        for name, path in sorted(stage_outputs.items()):
            inputs.append({"role": f"{role}:{name}", "path": str(path), "sha256": hash_file(path)})
    if second is not None:
        second_manifest = resolve_local_path(request["second_candidate_stage_manifest_path"], require_exists=True)
        inputs.append({"role": "second_candidate_stage_manifest", "path": str(second_manifest), "sha256": hash_file(second_manifest)})
    if risk_path is not None:
        inputs.append({"role": "risk_map", "path": str(risk_path), "sha256": hash_file(risk_path)})
    files = {"coverage-report.json": canonical_json(report), "cards.json": canonical_json(card_doc),
             "preview.md": "\n".join(preview).encode("utf-8")}
    inputs.extend(page_review_inputs)
    if page_review_report is not None:
        files["page-review-report.json"] = canonical_json(page_review_report)
    return resolve_stage_directory(job, request["stage_id"]), files, inputs


def run(request_path: Path) -> int:
    try:
        absolute_request = request_path if request_path.is_absolute() else Path.cwd() / request_path
        safe_request = resolve_local_path(str(absolute_request), require_exists=True)
        request = _validate_request(safe_request)
        manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
        registration = validate_job_manifest(manifest_path)
        job = registration["manifest"]
        target = resolve_stage_directory(job, request["stage_id"])
        normalized = {**request, "manifest_path": str(manifest_path),
                      "candidate_stage_manifest_path": str(resolve_local_path(request["candidate_stage_manifest_path"], require_exists=True)),
                      "expected_inventory_path": str(resolve_local_path(request["expected_inventory_path"], require_exists=True))}
        for key in ("second_candidate_stage_manifest_path", "risk_map_path", "page_review_path"):
            if key in request:
                normalized[key] = str(resolve_local_path(request[key], require_exists=True))
        request_hash = request_sha256(normalized)
        if target.exists():
            _, outputs = verify_existing_stage(target, request_hash)
            if "page_review_path" in request:
                load_review_stage(target / "stage-manifest.json")
            return _response("complete", "idempotent", sorted([*outputs, "stage-manifest.json"]))
        target, files, inputs = _review(request, safe_request, registration, job, request_hash)
        verify_stage_inputs({"manifest_path": str(manifest_path), "manifest": job}, inputs)
        output_records = [{"path": name, "sha256": sha256_bytes(data)} for name, data in sorted(files.items())]
        record: dict[str, Any] = {"schema_version": "1.0", "stage_type": "source_review", "job_id": job["job_id"],
                                  "input_identity": job["input_identity"], "stage_id": request["stage_id"],
                                  "source_sha256": job["source_sha256"], "request_sha256": request_hash,
                                  "inputs": inputs, "status": "complete", "outputs": output_records}
        record["manifest_sha256"] = stage_manifest_sha256(record)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.mkdir()
        try:
            for name, data in files.items():
                write_new_file(target / name, data)
            write_new_file(target / "stage-manifest.json", canonical_json(record))
        except (OSError, ContractError) as error:
            raise ContractError("stage_commit_failed", "Review stage commit was incomplete; retain it and retry with a new stage_id.") from error
        return _response("complete", "complete", [*files, "stage-manifest.json"])
    except ContractError as error:
        if error.code in {"candidate_pages_incomplete", "candidate_block_location_invalid", "expected_inventory_location_invalid", "controlled_test_forbidden",
                          "candidate_input_kind_mismatch",
                          "candidate_page_block_mismatch", "candidate_registration_mismatch", "candidate_source_mismatch",
                          "candidate_identity_mismatch", "candidate_inventory_mismatch", "expected_inventory_source_mismatch"}:
            status = "blocked"
        elif error.code in {"stage_commit_failed", "stage_conflict", "input_changed", "source_hash_mismatch", "policy_hash_mismatch"}:
            status = "conflict"
        else:
            status = "rejected"
        return _response(status, error.code, message=str(error))
    except (OSError, ValueError, KeyError, TypeError):
        return _response("rejected", "filesystem_or_manifest_error", message="Check the request, candidate stages, expected inventory, and registered files.")


def load_review_stage(stage_manifest_path: Path) -> dict[str, Any]:
    """Validate and recompute a committed review stage from its bound source inputs.

    This read-only public seam is intended for downstream consumers such as #6. It does
    not trust the saved coverage/card contents: it reloads and revalidates every input,
    runs the review rules again, and compares the resulting bytes with committed outputs.
    """
    validated_stage = validate_stage(stage_manifest_path, expected_stage_type="source_review")
    record = validated_stage["manifest"]
    output_paths: dict[str, Path] = validated_stage["output_paths"]
    roles = {item.get("role"): item.get("path") for item in record.get("inputs", []) if isinstance(item, dict)}
    required_roles = {"candidate_stage_manifest", "expected_inventory"}
    if not required_roles <= set(roles):
        raise ContractError("review_inputs_missing", "Committed review stage does not bind its candidate and expected inventory inputs.")
    job_manifest_path = Path(stage_manifest_path).resolve(strict=True).parent.parent.parent / "manifest.json"
    registration = validate_job_manifest(job_manifest_path)
    job = registration["manifest"]
    request: dict[str, Any] = {
        "schema_version": "1.0", "manifest_path": str(job_manifest_path), "stage_id": record["stage_id"],
        "candidate_stage_manifest_path": str(roles["candidate_stage_manifest"]),
        "expected_inventory_path": str(roles["expected_inventory"]),
    }
    if "second_candidate_stage_manifest" in roles:
        request["second_candidate_stage_manifest_path"] = str(roles["second_candidate_stage_manifest"])
    if "risk_map" in roles:
        request["risk_map_path"] = str(roles["risk_map"])
    if "page_review" in roles:
        page_report = load_json(output_paths["page-review-report.json"])
        page_input = next(item for item in record["inputs"] if item["role"] == "page_review")
        request.update(page_review_path=str(roles["page_review"]),
                       page_review_sha256=page_input["sha256"],
                       page_review_reviewer_id=page_report["reviewer"]["id"])
    normalized = {**request,
                  "manifest_path": str(resolve_local_path(request["manifest_path"], require_exists=True)),
                  "candidate_stage_manifest_path": str(resolve_local_path(request["candidate_stage_manifest_path"], require_exists=True)),
                  "expected_inventory_path": str(resolve_local_path(request["expected_inventory_path"], require_exists=True))}
    for key in ("second_candidate_stage_manifest_path", "risk_map_path", "page_review_path"):
        if key in request:
            normalized[key] = str(resolve_local_path(request[key], require_exists=True))
    if request_sha256(normalized) != record.get("request_sha256"):
        raise ContractError("review_request_hash_mismatch", "Review request identity does not match its committed stage.")
    target, recomputed_files, recomputed_inputs = _review(request, job_manifest_path, registration, job, record["request_sha256"])
    verify_stage_inputs({"manifest_path": str(job_manifest_path), "manifest": job}, recomputed_inputs)
    saved_inputs = record.get("inputs", [])
    if canonical_json(saved_inputs) != canonical_json(recomputed_inputs):
        raise ContractError("review_input_set_mismatch", "Recomputed review dependencies do not match the committed input list.")
    saved_files = {name: output_paths[name].read_bytes() for name in recomputed_files if name in output_paths}
    if saved_files != recomputed_files:
        # Older reviews reported extra chapter cards for inherited table cells.
        # A historical stage can still be read if it exactly replays that rule.
        _, legacy_files, legacy_inputs = _review(
            request, job_manifest_path, registration, job, record["request_sha256"], include_ancestor_cells=False,
        )
        if legacy_files != saved_files or legacy_inputs != recomputed_inputs:
            raise ContractError("review_recomputation_mismatch", "Committed review output differs from recomputed coverage and cards.")
    report = load_json(output_paths["coverage-report.json"])
    cards = load_json(output_paths["cards.json"])
    result = {"verified": True, "manifest": record, "coverage_report": report, "cards": cards,
              "output_paths": output_paths, "stage_dir": target}
    if "page_review" in roles:
        result["page_review"] = load_json(output_paths["page-review-report.json"])
    return result


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path, help="JSON source_review request")
    return run(parser.parse_args(argv).request)


if __name__ == "__main__":
    raise SystemExit(main())
