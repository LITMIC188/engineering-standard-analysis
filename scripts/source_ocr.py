"""Create traceable OCR candidates and page image evidence from a registered PDF."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any

from job_contract import (
    ContractError,
    canonical_json,
    hash_file,
    is_link_or_reparse,
    load_json,
    load_json_bytes,
    resolve_local_path,
    sha256_bytes,
    validate_job_manifest,
)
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
REQUEST_FIELDS = {"schema_version", "manifest_path", "stage_id", "backend_config_path", "input_kind"}
OPTIONAL_REQUEST_FIELDS = {"source_lang", "render_dpi", "minimum_confidence", "timeout_seconds"}
MODEL_ROLES = ("det", "cls", "rec")
OUTPUT_BASE = ("backend-run.json", "candidates.json", "inventory.json", "preview.md", "raw/ocr.json")
WORKER = Path(__file__).with_name("local_ocr_worker.py")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_HASH = re.compile(r"^[0-9a-f]{64}$")


def _response(status: str, code: str, output_files: list[str] | None = None, message: str | None = None) -> int:
    payload: dict[str, Any] = {
        "status": status,
        "code": code,
        "output_files": output_files or [],
        "next_steps": [] if status == "complete" else [message or "Inspect the registered inputs and retry with a new stage_id."],
    }
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return EXIT_CODES[status]


def _clean_child_environment() -> dict[str, str]:
    child_environment = os.environ.copy()
    child_environment.pop("PYTHONPATH", None)
    child_environment.pop("PYTHONHOME", None)
    child_environment["PYTHONIOENCODING"] = "utf-8"
    return child_environment


def _request(path: Path) -> dict[str, Any]:
    value = load_json(path)
    keys = set(value)
    if not REQUEST_FIELDS.issubset(keys) or keys - REQUEST_FIELDS - OPTIONAL_REQUEST_FIELDS:
        raise ContractError("invalid_request_fields", "Request fields do not match source_ocr schema 1.0.")
    if value.get("schema_version") != "1.0":
        raise ContractError("unsupported_schema_version", "Request schema_version must be '1.0'.")
    for key in ("manifest_path", "stage_id", "backend_config_path"):
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ContractError("invalid_request", f"{key} must be a non-empty string.")
    if value.get("input_kind") not in {"synthetic", "user_provided"}:
        raise ContractError("invalid_request", "input_kind must be synthetic or user_provided.")
    source_lang = value.get("source_lang", "und")
    if not isinstance(source_lang, str) or not source_lang.strip():
        raise ContractError("invalid_request", "source_lang must be a non-empty language tag.")
    dpi = value.get("render_dpi", 150)
    if not isinstance(dpi, int) or isinstance(dpi, bool) or not 72 <= dpi <= 300:
        raise ContractError("invalid_render_dpi", "render_dpi must be an integer from 72 through 300.")
    confidence = value.get("minimum_confidence", 0.8)
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ContractError("invalid_minimum_confidence", "minimum_confidence must be a finite number from 0 through 1.")
    timeout = value.get("timeout_seconds", 120)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 1800:
        raise ContractError("invalid_timeout", "timeout_seconds must be an integer from 1 through 1800.")
    return {**value, "source_lang": source_lang, "render_dpi": dpi, "minimum_confidence": float(confidence), "timeout_seconds": timeout}


def _regular_file(value: Any, field: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ContractError("invalid_backend_config", f"{field} must be a non-empty absolute path.")
    try:
        path = resolve_local_path(value, require_exists=True)
    except ContractError as error:
        if error.code == "path_missing":
            raise ContractError("backend_file_missing", f"Configured {field} does not exist.") from error
        raise
    if not path.is_file() or is_link_or_reparse(path):
        raise ContractError("backend_file_missing", f"Configured {field} is not a regular local file.")
    return path


def _validate_config(path: Path, input_kind: str) -> tuple[dict[str, Any], list[dict[str, str]]]:
    if is_link_or_reparse(path):
        raise ContractError("unsafe_backend_config", "Backend configuration cannot be a link or reparse point.")
    try:
        config = load_json(path)
    except ContractError as error:
        if error.code == "invalid_json":
            raise ContractError("invalid_backend_config", "Backend configuration is not valid UTF-8 JSON.") from error
        raise
    kind = config.get("backend_kind")
    if config.get("schema_version") != "1.0":
        raise ContractError("unsupported_backend_config", "Backend configuration schema_version must be '1.0'.")
    if kind not in {"rapidocr_onnxruntime", "controlled_test"}:
        raise ContractError("backend_unavailable", "Only the configured RapidOCR or explicit controlled_test backend is supported.")
    if kind == "controlled_test" and input_kind != "synthetic":
        raise ContractError("controlled_test_forbidden", "controlled_test is allowed only for synthetic input.")

    python_path = _regular_file(config.get("python_executable"), "python_executable")
    renderer_path = _regular_file(config.get("renderer_executable"), "renderer_executable")
    normalized: dict[str, Any] = {**config, "python_executable": str(python_path), "renderer_executable": str(renderer_path)}
    inputs = [{"role": "backend_config", "path": str(path), "sha256": hash_file(path)}]

    if kind == "rapidocr_onnxruntime":
        if set(config) != {"schema_version", "backend_kind", "python_executable", "renderer_executable", "models"}:
            raise ContractError("invalid_backend_config", "RapidOCR configuration fields do not match schema 1.0.")
        models = config.get("models")
        if not isinstance(models, dict) or set(models) != set(MODEL_ROLES):
            raise ContractError("invalid_backend_config", "RapidOCR models must declare det, cls, and rec.")
        checked: dict[str, dict[str, str]] = {}
        for role in MODEL_ROLES:
            record = models.get(role)
            if not isinstance(record, dict) or set(record) != {"path", "sha256"} or not _HASH.fullmatch(str(record.get("sha256", ""))):
                raise ContractError("invalid_backend_config", f"Model declaration for {role} must contain path and SHA256.")
            model_path = _regular_file(record.get("path"), f"models.{role}.path")
            actual_sha = hash_file(model_path)
            if actual_sha != record["sha256"]:
                raise ContractError("model_hash_mismatch", f"Configured {role} model contents do not match the declared SHA256.")
            checked[role] = {"path": str(model_path), "sha256": actual_sha}
            inputs.append({"role": f"model_{role}", "path": str(model_path), "sha256": actual_sha})
        normalized["models"] = checked
    else:
        expected = {"schema_version", "backend_kind", "python_executable", "renderer_executable", "renderer_arguments", "worker_command", "models"}
        if set(config) != expected or config.get("models") != {}:
            raise ContractError("invalid_backend_config", "controlled_test configuration fields do not match schema 1.0.")
        renderer_arguments = config.get("renderer_arguments")
        worker_command = config.get("worker_command")
        if not isinstance(renderer_arguments, list) or any(not isinstance(arg, str) or "\x00" in arg for arg in renderer_arguments):
            raise ContractError("invalid_backend_config", "Controlled renderer_arguments must be a string array.")
        if not isinstance(worker_command, list) or not worker_command or any(not isinstance(arg, str) or "\x00" in arg for arg in worker_command):
            raise ContractError("invalid_backend_config", "Controlled worker_command must be a non-empty string array.")
        worker_path = _regular_file(worker_command[0], "worker_command[0]")
        normalized["renderer_arguments"] = renderer_arguments
        normalized["worker_command"] = [str(worker_path), *worker_command[1:]]
        normalized["models"] = {}
        inputs.append({"role": "controlled_worker", "path": str(worker_path), "sha256": hash_file(worker_path)})
        seen_paths = {str(worker_path)}
        for role, arguments in (("controlled_worker_argument", worker_command[1:]), ("controlled_renderer", renderer_arguments)):
            for argument in arguments:
                candidate = Path(argument)
                if candidate.is_absolute() and candidate.is_file():
                    resolved_argument = _regular_file(argument, role)
                    if str(resolved_argument) not in seen_paths:
                        inputs.append({"role": role, "path": str(resolved_argument), "sha256": hash_file(resolved_argument)})
                        seen_paths.add(str(resolved_argument))
    return normalized, inputs


def _render(config: dict[str, Any], source: Path, output_dir: Path, dpi: int, timeout: int, expected_pages: int) -> tuple[list[bytes], dict[str, Any]]:
    output_dir.mkdir(parents=True)
    prefix = output_dir / "rendered"
    if config["backend_kind"] == "controlled_test":
        argv = [config["renderer_executable"], *config["renderer_arguments"], "--pdf", str(source), "--output-dir", str(output_dir), "--dpi", str(dpi), "--expected-pages", str(expected_pages)]
    else:
        argv = [config["renderer_executable"], "-r", str(dpi), "-png", str(source), str(prefix)]
    try:
        result = subprocess.run(argv, shell=False, capture_output=True, timeout=timeout, check=False, env=_clean_child_environment())
    except subprocess.TimeoutExpired as error:
        raise ContractError("renderer_timeout", "The configured PDF renderer exceeded its timeout.") from error
    except OSError as error:
        raise ContractError("renderer_unavailable", "The configured PDF renderer could not be started.") from error
    renderer_record = {"executable": config["renderer_executable"], "dpi": dpi, "exit_code": result.returncode}
    if result.returncode != 0:
        renderer_record["stderr_sha256"] = sha256_bytes((result.stderr or b"")[:65536])
        raise ContractError("renderer_failed", "The configured PDF renderer returned a non-zero exit code.")

    pattern = re.compile(r"page-(\d+)\.png" if config["backend_kind"] == "controlled_test" else r"rendered-(\d+)\.png")
    page_files: dict[int, Path] = {}
    for item in output_dir.iterdir():
        match = pattern.fullmatch(item.name)
        if match is None:
            raise ContractError("renderer_page_set_invalid", "Renderer output contains a file outside the configured page naming protocol.")
        page_no = int(match.group(1))
        if page_no in page_files:
            raise ContractError("renderer_page_set_invalid", "Renderer output contains duplicate page numbers.")
        page_files[page_no] = item
    if set(page_files) != set(range(1, expected_pages + 1)):
        raise ContractError("renderer_page_set_invalid", "Renderer output must contain exactly one contiguous, one-based PNG per registered page.")
    images: list[bytes] = []
    for page_no in range(1, expected_pages + 1):
        item = page_files[page_no]
        resolved = resolve_local_path(str(item), require_exists=True)
        if not resolved.is_file() or is_link_or_reparse(resolved) or not resolved.read_bytes().startswith(PNG_SIGNATURE):
            raise ContractError("renderer_image_invalid", "Renderer output includes a missing, linked, or non-PNG page image.")
        images.append(resolved.read_bytes())
    return images, renderer_record


def _finite_score(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value <= 1


def _worker_page(config: dict[str, Any], image_path: Path, page: int, image_sha: str, timeout: int) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    payload = {"schema_version": "1.0", "page": page, "image_path": str(image_path), "image_sha256": image_sha}
    if config["backend_kind"] == "rapidocr_onnxruntime":
        payload.update({"backend_kind": "rapidocr_onnxruntime", "models": config["models"]})
        argv = [config["python_executable"], str(WORKER)]
    else:
        payload["backend_kind"] = "controlled_test"
        argv = list(config["worker_command"])
    try:
        result = subprocess.run(argv, input=canonical_json(payload), shell=False, capture_output=True, timeout=timeout, check=False, env=_clean_child_environment())
    except subprocess.TimeoutExpired:
        return None, {"page": page, "status": "failed", "error": "worker_timeout", "exit_code": None}
    except OSError:
        return None, {"page": page, "status": "failed", "error": "worker_unavailable", "exit_code": None}
    record: dict[str, Any] = {"page": page, "exit_code": result.returncode}
    if result.returncode != 0:
        record.update({"status": "failed", "error": "worker_nonzero_exit", "stderr_sha256": sha256_bytes((result.stderr or b"")[:65536])})
        return None, record
    try:
        response = load_json_bytes(result.stdout)
    except ContractError:
        record.update({"status": "failed", "error": "worker_invalid_json"})
        return None, record
    if not isinstance(response, dict) or response.get("schema_version") != "1.0" or response.get("page") != page or not isinstance(response.get("result"), list):
        record.update({"status": "failed", "error": "worker_invalid_response"})
        return None, record
    if config["backend_kind"] == "rapidocr_onnxruntime":
        if response.get("backend_kind") != "rapidocr_onnxruntime" or response.get("component") != "rapidocr-onnxruntime" or not isinstance(response.get("component_version"), str) or not response["component_version"]:
            record.update({"status": "failed", "error": "worker_runtime_unverified"})
            return None, record
        if response["component_version"] != "1.4.4":
            record.update({"status": "failed", "error": "worker_version_mismatch", "component_version": response["component_version"]})
            return None, record
    elif response.get("component") != "controlled-test-worker" or not isinstance(response.get("component_version"), str):
        record.update({"status": "failed", "error": "worker_invalid_response"})
        return None, record
    record.update({"status": "ok" if response["result"] else "empty", "component": response["component"], "component_version": response["component_version"]})
    return response, record


def _bbox(value: Any) -> list[float] | None:
    if not isinstance(value, list) or not value:
        return None
    try:
        points = [[float(point[0]), float(point[1])] for point in value]
        if any(not math.isfinite(coordinate) for point in points for coordinate in point):
            return None
        return [min(point[0] for point in points), min(point[1] for point in points), max(point[0] for point in points), max(point[1] for point in points)]
    except (TypeError, ValueError, IndexError):
        if len(value) == 4 and all(isinstance(item, (int, float)) and math.isfinite(item) for item in value):
            return [float(item) for item in value]
        return None


def _inventory(source_file: str, source_sha: str, pages: list[dict[str, Any]], blocks: list[dict[str, Any]]) -> dict[str, Any]:
    domains: dict[str, dict[str, Any]] = {name: {"status": "unknown", "items": []} for name in ("pages", "chapters", "normative_annexes", "tables", "figures", "references")}
    block_map: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        block_map.setdefault(block["source"]["pdf_page"], []).append(block)

    def add(domain: str, label: str, source: dict[str, Any], status: str, evidence: list[str]) -> None:
        digest = hashlib.sha256(canonical_json([domain, source, label])).hexdigest()[:20]
        domains[domain]["items"].append({"item_id": f"I-{digest}", "kind": domain, "label": label, "source": source, "status": status, "evidence_refs": evidence})

    for page in pages:
        number = page["pdf_page"]
        source = {"file": source_file, "sha256": source_sha, "pdf_page": number, "block_ids": page["block_ids"]}
        add("pages", f"PDF physical page {number}; OCR status: {page['text_status']}", source, "candidate" if page["text_status"] == "ocr_candidate" else "unknown", [f"raw/pages/{number}", f"page-image:{page['image_path']}"])
        text = "\n".join(item["original_text"] for item in block_map.get(number, []))
        patterns = {
            "chapters": re.compile(r"^(?:\d+(?:\.\d+)*\s+\S|(?:chapter|section)\s+\S)", re.I),
            "normative_annexes": re.compile(r"\b(?:normative\s+)?(?:appendix|annex)\s+[A-Z0-9]+", re.I),
            "tables": re.compile(r"^(?:table|tab\.)\s*\d+", re.I),
            "figures": re.compile(r"^(?:figure|fig\.)\s*\d+", re.I),
            "references": re.compile(r"^(?:references|bibliography)\s*$|^\[\d+\]\s+", re.I),
        }
        for line in (line.strip() for line in text.splitlines()):
            if not line:
                continue
            for domain, pattern in patterns.items():
                if pattern.search(line):
                    matched_block: dict[str, Any] | None = None
                    for item in block_map.get(number, []):
                        if line in item["original_text"]:
                            matched_block = item
                            break
                    if matched_block is not None:
                        location = {"file": source_file, "sha256": source_sha, "pdf_page": number, "block_ids": [matched_block["block_id"]]}
                        add(domain, line, location, "candidate", [f"candidate-block:{matched_block['block_id']}"])
    for domain, record in domains.items():
        if not record["items"]:
            add(domain, f"No {domain} candidates detected; presence remains unknown.", {"file": source_file, "sha256": source_sha, "pdf_page": None, "block_ids": []}, "unknown", [])
        record["status"] = "candidate_scan_only" if all(item["status"] == "candidate" for item in record["items"]) else "unknown"
    return {"schema_version": "1.0", "source_sha256": source_sha, "domains": domains}


def _preview(pages: list[dict[str, Any]], blocks: list[dict[str, Any]]) -> str:
    lines = ["# OCR source candidates", "", "> Draft only — OCR output is unreviewed and does not establish source completeness or accuracy.", ""]
    by_page: dict[int, list[dict[str, Any]]] = {}
    for block in blocks:
        by_page.setdefault(block["source"]["pdf_page"], []).append(block)
    for page in pages:
        lines.extend([f"## PDF page {page['pdf_page']}", "", f"Status: {page['text_status']}", f"Page image: `{page['image_path']}` · SHA256 `{page['image_sha256']}`"])
        if page["warnings"]:
            lines.append("Warnings: " + "; ".join(page["warnings"]))
        for block in by_page.get(page["pdf_page"], []):
            lines.extend(["", f"### {block['block_id']} · {block['source']['locator']}", "", "```text", block["original_text"], "```"])
        if not by_page.get(page["pdf_page"]):
            lines.extend(["", "[No text was detected by OCR; the page image remains the evidence and content status is unknown.]"])
        lines.append("")
    lines.extend(["## Inventory notice", "", "Chapter, annex, table, figure, and reference findings are candidates only. An empty OCR result is not proof that the page is blank.", ""])
    return "\n".join(lines)


def _extract(request: dict[str, Any], validated: dict[str, Any], config: dict[str, Any], inputs: list[dict[str, str]], manifest_path: Path) -> tuple[dict[str, bytes], list[dict[str, Any]]]:
    manifest = validated["manifest"]
    source_path = resolve_local_path(str(manifest["source_pdf"]), require_exists=True)
    source_before = hash_file(source_path)
    if source_before != manifest["source_sha256"]:
        raise ContractError("source_hash_mismatch", "Registered PDF bytes no longer match their manifest.")
    renderer_record: dict[str, Any]
    raw_pages: list[dict[str, Any]] = []
    candidate_pages: list[dict[str, Any]] = []
    blocks: list[dict[str, Any]] = []
    files: dict[str, bytes] = {}
    run_records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="esa-source-ocr-") as temporary:
        render_dir = Path(temporary) / "rendered"
        image_data, renderer_record = _render(config, source_path, render_dir, request["render_dpi"], request["timeout_seconds"], manifest["physical_pages"])
        collisions: set[str] = set()
        for page_number, image_bytes in enumerate(image_data, start=1):
            image_name = f"pages/page-{page_number:04d}.png"
            image_hash = sha256_bytes(image_bytes)
            files[image_name] = image_bytes
            temporary_image = render_dir / f"page-{page_number:04d}.png"
            temporary_image.write_bytes(image_bytes)
            worker_result, worker_record = _worker_page(config, temporary_image, page_number, image_hash, request["timeout_seconds"])
            raw_result = [] if worker_result is None else worker_result["result"]
            raw_pages.append({"pdf_page": page_number, "image_path": image_name, "image_sha256": image_hash, "status": worker_record["status"], "error": worker_record.get("error"), "result": raw_result})
            page_block_ids: list[str] = []
            warnings: list[str] = []
            page_text_status = "failed" if worker_result is None else "empty"
            if worker_result is None:
                warnings.append(str(worker_record.get("error", "ocr_page_failed")))
            else:
                accepted: list[dict[str, Any]] = []
                low_confidence = False
                for raw_index, item in enumerate(raw_result, start=1):
                    if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip() or not _finite_score(item.get("confidence")):
                        warnings.append("unusable_ocr_result_item")
                        continue
                    text = item["text"]
                    score = float(item["confidence"])
                    low_confidence = low_confidence or score < request["minimum_confidence"]
                    block_id = stable_block_id(str(manifest["input_identity"]), page_number, raw_index, "text")
                    if block_id in collisions:
                        raise ContractError("block_id_collision", "OCR candidate block identifier collision detected.")
                    collisions.add(block_id)
                    page_block_ids.append(block_id)
                    block = {
                        "block_id": block_id, "kind": "text", "original_text": text, "source_lang": request["source_lang"],
                        "read_order": raw_index,
                        "source": {"file": str(source_path), "sha256": manifest["source_sha256"], "pdf_page": page_number,
                                   "page_kind": "pdf", "locator": f"PDF page {page_number}, OCR reading order {raw_index}", "bbox": _bbox(item.get("bbox"))},
                        "quality_status": "low_confidence_candidate_unreviewed" if score < request["minimum_confidence"] else "candidate_unreviewed",
                        "confidence": score, "evidence_refs": [f"raw/pages/{page_number}", f"page-image:{image_name}"],
                    }
                    blocks.append(block)
                    accepted.append(block)
                if accepted:
                    page_text_status = "low_confidence" if low_confidence else "ocr_candidate"
                    if low_confidence:
                        warnings.append("below_minimum_confidence")
                else:
                    warnings.append("no_text_detected_by_ocr")
            candidate_pages.append({"pdf_page": page_number, "block_ids": page_block_ids, "text_status": page_text_status, "warnings": warnings,
                                    "image_path": image_name, "image_sha256": image_hash})
            run_records.append({**worker_record, "image_path": image_name, "image_sha256": image_hash, "block_ids": page_block_ids})
    source_after = hash_file(source_path)
    if source_before != source_after:
        raise ContractError("source_changed_during_ocr", "The registered PDF changed while OCR was running.")
    input_after = [{"role": item["role"], "path": item["path"], "sha256": item["sha256"]} for item in inputs]
    verify_stage_inputs({"manifest_path": str(manifest_path), "manifest": manifest}, input_after)
    inventory = _inventory(str(source_path), source_after, candidate_pages, blocks)
    if config["backend_kind"] == "rapidocr_onnxruntime":
        verified_runtime = next((item for item in run_records if item.get("component") == "rapidocr-onnxruntime" and item.get("component_version") == "1.4.4"), None)
        if verified_runtime is None:
            raise ContractError("ocr_runtime_unverified", "No page completed a verified RapidOCR 1.4.4 invocation; local execution remains unverified.")
        component = str(verified_runtime["component"])
        component_version = str(verified_runtime["component_version"])
        execution_kind = "actual_local"
    else:
        verified_runtime = next((item for item in run_records if item.get("component") == "controlled-test-worker"), None)
        component = "controlled-test-worker"
        component_version = verified_runtime["component_version"] if verified_runtime is not None else "unavailable"
        execution_kind = "controlled_test"
    candidates = {
        "schema_version": "1.0", "job_id": manifest["job_id"], "input_identity": manifest["input_identity"],
        "standard_id": manifest["standard_id"], "edition": manifest["edition"],
        "source": {"file": str(source_path), "sha256": source_after, "physical_pages": manifest["physical_pages"]},
        "input_kind": request["input_kind"],
        "producer": {"kind": "ocr", "component": component, "component_version": component_version, "execution_kind": execution_kind},
        "pages": candidate_pages, "blocks": blocks,
        "limitations": ["OCR results are unreviewed candidates; confidence is an engine routing score, not proof of accuracy.", "Empty or failed OCR pages remain unknown; page images are retained as evidence."],
        "review_status": "unreviewed", "source_complete": False,
    }
    raw = {"schema_version": "1.0", "job_id": manifest["job_id"], "input_identity": manifest["input_identity"],
           "source_sha256": source_after, "backend_kind": config["backend_kind"], "pages": raw_pages}
    raw_bytes = canonical_json(raw)
    candidate_bytes = canonical_json(candidates)
    inventory_bytes = canonical_json(inventory)
    files["raw/ocr.json"] = raw_bytes
    files["candidates.json"] = candidate_bytes
    files["inventory.json"] = inventory_bytes
    files["preview.md"] = _preview(candidate_pages, blocks).encode("utf-8")
    backend_run = {
        "schema_version": "1.0", "backend_kind": config["backend_kind"],
        "execution_kind": execution_kind,
        "component": component,
        "component_version": component_version,
        "adapter_sha256": hash_file(Path(__file__)), "worker_sha256": hash_file(WORKER),
        "source_sha256": source_after, "model_sha256": {role: record["sha256"] for role, record in config["models"].items()},
        "renderer": renderer_record, "pages": run_records,
        "output_sha256": {"raw/ocr.json": sha256_bytes(raw_bytes), "candidates.json": sha256_bytes(candidate_bytes),
                          "inventory.json": sha256_bytes(inventory_bytes), **{name: sha256_bytes(data) for name, data in files.items() if name.startswith("pages/")}},
    }
    files["backend-run.json"] = canonical_json(backend_run)
    return files, input_after


def run(request_path: Path) -> int:
    try:
        request = _request(request_path)
        manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
        validated = validate_job_manifest(manifest_path)
        manifest = validated["manifest"]
        target = resolve_stage_directory(manifest, request["stage_id"])
        try:
            config_path = resolve_local_path(request["backend_config_path"], require_exists=True)
        except ContractError as error:
            if error.code == "path_missing":
                raise ContractError("backend_config_missing", "The explicitly configured OCR backend file does not exist.") from error
            raise
        config, extra_inputs = _validate_config(config_path, request["input_kind"])
        normalized_request = {**request, "manifest_path": str(manifest_path), "backend_config_path": str(config_path)}
        request_hash = request_sha256(normalized_request)
        if target.exists():
            _, existing_outputs = verify_existing_stage(target, request_hash)
            return _response("complete", "idempotent", sorted([*existing_outputs, "stage-manifest.json"]))
        inputs = artifact_inputs(manifest_path, validated) + extra_inputs
        files, inputs = _extract(request, validated, config, inputs, manifest_path)
        verify_stage_inputs({"manifest_path": str(manifest_path), "manifest": manifest}, inputs)
        output_records = [{"path": name, "sha256": sha256_bytes(contents)} for name, contents in sorted(files.items())]
        record: dict[str, Any] = {
            "schema_version": "1.0", "stage_type": "source_ocr", "job_id": manifest["job_id"],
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
        except (OSError, ContractError) as error:
            raise ContractError("stage_commit_failed", "OCR stage commit was incomplete; retain it and retry with a new stage_id.") from error
        return _response("complete", "complete", sorted([*files, "stage-manifest.json"]))
    except ContractError as error:
        if error.code in {"backend_unavailable", "backend_file_missing", "backend_config_missing", "model_hash_mismatch", "renderer_unavailable", "renderer_failed", "renderer_timeout", "renderer_page_count_mismatch", "renderer_page_set_invalid", "renderer_image_invalid", "controlled_test_forbidden", "ocr_runtime_unverified"}:
            status = "blocked"
        elif error.code in {"stage_commit_failed", "stage_conflict", "input_changed", "source_changed_during_ocr", "source_hash_mismatch", "policy_hash_mismatch"}:
            status = "conflict"
        else:
            status = "rejected"
        return _response(status, error.code, message=str(error))
    except (OSError, ValueError, KeyError, TypeError):
        return _response("rejected", "filesystem_or_manifest_error", message="Check the request, registration, backend configuration, and local files.")


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path, help="JSON source_ocr request")
    args = parser.parse_args(argv)
    return run(args.request)


if __name__ == "__main__":
    raise SystemExit(main())
