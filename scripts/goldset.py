"""Create annotation sets, freeze user answers and score blind model results."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path
from json_io import configure_utf8_output
from requirements_draft import load_requirements_stage
from semantic_review import load_semantic_stage
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_workflow_document,
    validate_workflow_job, validate_workflow_stage)
from workflow_task import validate_task_execution

EXIT = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}
CATEGORIES = ("number", "unit", "negation", "condition", "safety")
_COVERAGE_POLICIES = {"coverage_v3", "coverage_v4", "coverage_v5", "coverage_v6"}
_OCR_RISK_POLICIES = _COVERAGE_POLICIES | {"ocr_risk_v2"}
_UNIT_NAMES = r"(?:mm|cm|km|kg|mg|MPa|kPa|Pa|bar|°C|Hz|kHz|V|A|W|%|s|min|h)"
_UNIT_PATTERN = re.compile(r"(?<![A-Za-z0-9_])" + _UNIT_NAMES + r"(?![A-Za-z0-9_])", re.I)
_NUMBER_PATTERN = re.compile(r"(?<![A-Za-z0-9_])[+-]?\d+(?:[.,]\d+)?(?:\s*[–—-]\s*\d+(?:[.,]\d+)?)?(?![A-Za-z0-9_])")
_OCR_RISK_NUMBER_PATTERN = re.compile(
    r"(?<![0-9])[+-]?\d[0-9oOIl]*(?:[.,][0-9oOIl]+)?(?=" +
    _UNIT_NAMES + r"(?![A-Za-z0-9_])|[^A-Za-z0-9_]|$)", re.I)
_NEGATION_PATTERN = re.compile(r"\b(?:not|no|never|without|neither|nor)\b|不得|不应|不可以|禁止|未|无")
_CONDITION_PATTERN = re.compile(r"\b(?:if|unless|when|except|only if|provided that)\b|若|如果|除非|当(?:……)?时|条件|仅当")
_COVERAGE_UNIT_NAMES = r"(?:(?i:" + _UNIT_NAMES + r")|N)"
_COVERAGE_UNIT_PATTERN = re.compile(r"(?<![A-Za-z_])" + _COVERAGE_UNIT_NAMES + r"(?![A-Za-z0-9_])")
_CELSIUS_UNIT_PATTERN = re.compile(r"(?<![A-Za-z_])(?:" + _COVERAGE_UNIT_NAMES + r"|℃)(?![A-Za-z0-9_])")
_V5_CONDITION_END = re.compile(
    r"(?:[，,。；;！？?!\s]|不得|不应|不能|应|须|需|可|则|将|仍|即|要|应该|必须|可以|需要|便|就|$)")
_V5_NEGATION_PATTERN = re.compile(_NEGATION_PATTERN.pattern + r"|不适宜")
_NUMERIC_COMPARISON = re.compile(
    r"(?<![<>=≤≥])(?:[<>]=|[<>≤≥])"
    r"(?=[ \t\u00a0\u202f]*(?:(?:DN|PN|Class)[ \t\u00a0\u202f]*)?[+−-]?(?:\d|[.,]\d))", re.I)
_COVERAGE_NUMBER_PATTERN = re.compile(
    r"(?<![0-9])[+-]?\d[0-9oOIl]*(?:[.,][0-9oOIl]+)?(?=" +
    _COVERAGE_UNIT_NAMES + r"(?![A-Za-z0-9_])|[^A-Za-z0-9_]|$)")
_COVERAGE_CONDITION_PATTERN = re.compile(_CONDITION_PATTERN.pattern, re.I)


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _evaluation_metadata(document: dict[str, Any]) -> dict[str, Any]:
    if not document.get("evaluation_only"):
        return {}
    expected = {"evaluation_only": True, "source_status": "source_pending_review",
        "pass_eligible": False, "human_reviewed": False}
    if any(document.get(key) != value or type(document.get(key)) is not type(value)
            for key, value in expected.items()):
        raise WorkflowError("evaluation_scope_invalid", "Evaluation artifacts must retain pending, unreviewed, non-pass-eligible status.")
    return expected


def _response(status: str, code: str, files: list[str] | None = None) -> int:
    print(json.dumps({"status": status, "code": code, "output_files": files or [],
        "next_steps": [] if status == "complete" else ["Inspect the source evidence and retry with a new stage_id."]},
        ensure_ascii=False, sort_keys=True))
    return EXIT[status]


def _span(text: Any) -> bool:
    return isinstance(text, dict) and set(text) == {"start", "end", "quote"} and \
        isinstance(text["start"], int) and not isinstance(text["start"], bool) and \
        isinstance(text["end"], int) and not isinstance(text["end"], bool) and \
        isinstance(text["quote"], str) and 0 <= text["start"] < text["end"]


def _chinese_condition_spans(source_text: str) -> list[dict[str, Any]]:
    """Visit each character once, retaining the first opener until a terminator or boundary."""
    spans: list[dict[str, Any]] = []
    start: int | None = None
    for index, char in enumerate(source_text):
        if char in "。；;！？?!\n\r":
            start = None
        elif start is None and char in "如当":
            if index == 0 or not "\u4e00" <= source_text[index - 1] <= "\u9fff":
                start = index
        elif start is not None and char == "时" and _V5_CONDITION_END.match(source_text, index + 1):
            spans.append({"start": start, "end": index + 1, "quote": source_text[start:index + 1]})
            start = None
    return spans


def source_candidate_spans(source_text: str, *, policy: str = "legacy_v1") -> list[dict[str, Any]]:
    """Find review leads in exact source text; these are candidates, not truth labels."""
    candidates: dict[tuple[str, int, int], dict[str, Any]] = {}
    if policy != "legacy_v1" and policy not in _OCR_RISK_POLICIES:
        raise WorkflowError("candidate_scan_policy_invalid", "Unknown source candidate scanning policy.")
    coverage_policy = policy in _COVERAGE_POLICIES
    chinese_conditions = policy in {"coverage_v5", "coverage_v6"}
    unit_pattern = (_CELSIUS_UNIT_PATTERN if policy == "coverage_v4" or chinese_conditions else
        _COVERAGE_UNIT_PATTERN if coverage_policy else _UNIT_PATTERN)
    condition_pattern = _COVERAGE_CONDITION_PATTERN if coverage_policy else _CONDITION_PATTERN
    negation_pattern = _V5_NEGATION_PATTERN if chinese_conditions else _NEGATION_PATTERN
    patterns: tuple[tuple[str, re.Pattern[str]], ...] = (("number", _NUMBER_PATTERN), ("unit", unit_pattern),
        ("negation", negation_pattern), ("condition", condition_pattern))
    if policy in _OCR_RISK_POLICIES:
        patterns += (("number", _COVERAGE_NUMBER_PATTERN if coverage_policy else _OCR_RISK_NUMBER_PATTERN),)
    if policy == "coverage_v6":
        patterns += (("condition", _NUMERIC_COMPARISON),)
    for category, pattern in patterns:
        for match in pattern.finditer(source_text):
            if coverage_policy and category == "unit" and match.group(0) == "a":
                continue
            span = {"start": match.start(), "end": match.end(), "quote": match.group(0)}
            candidates[(category, match.start(), match.end())] = {"category": category, "span": span}
    if chinese_conditions:
        for condition_span in _chinese_condition_spans(source_text):
            candidates[("condition", condition_span["start"], condition_span["end"])] = {"category": "condition", "span": condition_span}
    return sorted(candidates.values(), key=lambda item: (item["span"]["start"], item["category"], item["span"]["end"]))


def _categories(card: dict[str, Any], safety_blocks: set[str]) -> list[str]:
    source = card["source_span"]["quote"]
    values: list[str] = []
    if re.search(r"\d", source):
        values.append("number")
    if re.search(r"\b(?:mm|cm|m|km|kg|g|mg|mpa|kpa|pa|bar|°c|hz|khz|v|a|w|%|s|min|h)\b", source, re.I):
        values.append("unit")
    if card.get("category") == "negation":
        values.append("negation")
    if card.get("category") == "condition":
        values.append("condition")
    if card["block_id"] in safety_blocks:
        values.append("safety")
    return list(dict.fromkeys(values))


def _build_samples(job: dict[str, Any], req_stage: dict[str, Any], sem_stage: dict[str, Any] | None,
                   *, source_only: bool = False, candidate_scan_policy: str | None = None) -> dict[str, Any]:
    requirements = req_stage["requirements"]
    cards = sem_stage["cards"] if sem_stage else []
    safety_requirements = {row.get("requirement_id") for row in req_stage["risk_queue"].get("items", [])
        if row.get("risk_tier") == "safety_critical"}
    safety_spans: dict[str, list[dict[str, Any]]] = {}
    for row in requirements.get("requirements", []):
        if row.get("requirement_id") in safety_requirements:
            for span in row.get("source_spans", []):
                safety_spans.setdefault(span["block_id"], []).append(span)
    identities = ("job_id", "input_identity", "standard_id", "edition", "source_sha256")
    if any(requirements.get(key) != job["manifest"].get(key) or
            (sem_stage and sem_stage["report"].get(key) != job["manifest"].get(key)) for key in identities):
        raise WorkflowError("goldset_identity_mismatch", "Requirements and semantic stages must belong to this exact registered source.")
    if sem_stage and req_stage["stage"]["manifest"]["job_id"] != sem_stage["report"]["job_id"]:
        raise WorkflowError("goldset_identity_mismatch", "Goldset inputs must belong to the same registered job.")
    requirement_roles = {item["role"]: item["path"] for item in req_stage["stage"]["manifest"]["inputs"]}
    requirement_task_stage = validate_workflow_stage(Path(requirement_roles["task_stage_manifest"]), expected_stage_type="requirements_export", allow_controlled_test=True)
    requirement_task = load_workflow_request(requirement_task_stage["output_paths"]["task.json"], "requirements_draft_task")
    semantic_task = None
    if sem_stage:
        semantic_roles = {item["role"]: item["path"] for item in sem_stage["stage"]["manifest"]["inputs"]}
        task_stage = validate_workflow_stage(Path(semantic_roles["task_stage_manifest"]), expected_stage_type="semantic_export", allow_controlled_test=True)
        semantic_task = load_workflow_request(task_stage["output_paths"]["task.json"], "semantic_review_task")
    lineage_task = semantic_task or requirement_task
    if (lineage_task["input_kind"] != requirement_task["input_kind"] or
            lineage_task["test_only"] != requirement_task["test_only"] or
            lineage_task["execution_kind"] != requirement_task["execution_kind"] or
            req_stage["input_kind"] != requirement_task["input_kind"]):
        raise WorkflowError("goldset_lineage_mismatch", "Typed upstream inputs disagree on source kind or test-only status.")
    evaluation = _evaluation_metadata(lineage_task)
    if sem_stage and bool(sem_stage.get("evaluation_only")) != bool(evaluation):
        raise WorkflowError("evaluation_scope_invalid", "Semantic task and imported report disagree on evaluation scope.")
    if evaluation:
        if candidate_scan_policy not in _OCR_RISK_POLICIES:
            raise WorkflowError("candidate_scan_policy_invalid", "New H1 evaluation exports require the version-bound OCR-risk policy.")
        bound_requirements = req_stage["stage"]["output_paths"]["requirements.json"].parent / "stage-manifest.json"
        requirement_blocks = {block["block_id"]: block for block in requirement_task["blocks"]}
        composite_units = None
        if semantic_task is not None:
            articles_path = Path(semantic_task["articles_stage_manifest_path"])
            if load_json(articles_path).get("stage_type") == "evaluation_units":
                from evaluation_units import load_evaluation_units_stage

                composite_units = load_evaluation_units_stage(articles_path,
                    allow_controlled_test=True, allow_evaluation_only=True)
                if Path(composite_units["requirements_stage_manifest_path"]).resolve() != bound_requirements.resolve():
                    raise WorkflowError("evaluation_lineage_mismatch", "Composite units bind another requirements stage.")
                requirement_blocks = {block["block_id"]: block for block in composite_units["blocks"]}
        if (requirement_task["source_mode"] != "pending_review" or
                Path(lineage_task["requirements_stage_manifest_path"]).resolve() != bound_requirements.resolve() or
                any(block["block_id"] not in requirement_blocks or
                    block["original_text"] != requirement_blocks[block["block_id"]]["original_text"] or
                    block["source"] != requirement_blocks[block["block_id"]]["source"] for block in lineage_task["blocks"])):
            raise WorkflowError("evaluation_lineage_mismatch", "Evaluation samples require the exact pending requirements stage and source blocks bound by the semantic task.")
        if composite_units is not None:
            for unit in composite_units["units"]:
                # Reconstruction offsets differ from raw OCR offsets. A safety candidate
                # covers the complete unit rather than inventing an offset conversion.
                if any(any(part["start"] <= risk_span["start"] and part["end"] >= risk_span["end"]
                           for risk_span in safety_spans.get(part["block_id"], []))
                       for part in unit["source_spans"]):
                    block = requirement_blocks[unit["unit_id"]]
                    safety_spans[unit["unit_id"]] = [{"start": 0, "end": len(block["original_text"]),
                        "quote": block["original_text"]}]
    task_blocks = {block["block_id"]: block for block in lineage_task["blocks"]}
    if sem_stage is not None and semantic_task is not None:
        semantic_result = load_json(sem_stage["output_paths"]["result.json"])["result"]
    else:
        trace_path = Path(requirement_roles["trace"])
        trace = load_workflow_request(trace_path, "workflow_trace")
        semantic_result = {"producer": {"execution_kind": req_stage["model_execution_kind"],
            **{key: trace[key] for key in ("model", "effort", "task_ref")}}}
    chosen: dict[str, dict[str, Any]] = {}
    for block_id, block in task_blocks.items():
        if not source_only and block.get("translation") is None:
            continue
        candidates = source_candidate_spans(block["original_text"], policy=candidate_scan_policy or "legacy_v1")
        if block_id in safety_spans:
            known = {(item["category"], item["span"]["start"], item["span"]["end"], item["span"]["quote"]) for item in candidates}
            for source_span in safety_spans[block_id]:
                key = ("safety", source_span["start"], source_span["end"], source_span["quote"])
                if key not in known:
                    candidates.append({"category": key[0], "span": {"start": key[1], "end": key[2], "quote": key[3]}})
                    known.add(key)
        for candidate in candidates:
            category, source_span = candidate["category"], candidate["span"]
            if source_only:
                translation_text = None
            else:
                translation_text = block["translation"]
                assert isinstance(translation_text, str)
            source_locator = None
            if source_only:
                source_locator = {"path": block["source"]["file"], "sha256": block["source"]["sha256"],
                    "pdf_page": block["source"]["pdf_page"], "locator": block["source"]["locator"], "block_id": block_id}
            translation_span = None
            translation_hash = None
            if translation_text is not None:
                translation_span = {"start": 0, "end": len(translation_text), "quote": translation_text}
                translation_hash = _sha(translation_text.encode())
            body = {"block_id": block_id, "category": category, "source_span": source_span,
                "translation_required": not source_only,
                "translation_span": translation_span,
                "source_locator": source_locator,
                "source_text": block["original_text"], "translation_text": translation_text,
                "source_content_sha256": _sha(block["original_text"].encode()),
                "translation_content_sha256": translation_hash, "uncertain": False}
            sample_id = "GS-" + _sha(canonical_json(body))[:24]
            chosen[sample_id] = {"sample_id": sample_id, **body}
    source_execution = lineage_task["execution_kind"]
    model_execution = semantic_result["producer"]["execution_kind"]
    requirement_execution = req_stage["execution_kind"]
    requirement_source_execution = req_stage["source_execution_kind"]
    requirement_model_execution = req_stage["model_execution_kind"]
    execution_lineage = {source_execution, model_execution, requirement_execution,
        requirement_source_execution, requirement_model_execution}
    aggregate_execution = "controlled_test" if "controlled_test" in execution_lineage else "actual_local"
    evidence_kind = "test_only" if req_stage["evidence_kind"] == "test_only" or (sem_stage is not None and sem_stage["evidence_kind"] == "test_only") else "actual"
    samples = {"schema_version": "1.0", "job_id": job["manifest"]["job_id"],
        "input_identity": job["manifest"]["input_identity"], "standard_id": job["manifest"]["standard_id"],
        "edition": job["manifest"]["edition"], "source_sha256": job["manifest"]["source_sha256"],
        "input_kind": lineage_task["input_kind"], "execution_kind": aggregate_execution,
        "source_execution_kind": source_execution, "model_execution_kind": model_execution,
        "requirements_execution_kind": requirement_execution,
        "requirements_source_execution_kind": requirement_source_execution,
        "requirements_model_execution_kind": requirement_model_execution,
        "requirements_evidence_kind": req_stage["evidence_kind"],
        "evidence_kind": evidence_kind, "source_mode": "source_only" if source_only else "paired_translation",
        "producer": semantic_result["producer"],
        "test_only": bool(req_stage["test_only"] or (sem_stage is not None and sem_stage["test_only"])), "samples": list(chosen.values())}
    samples.update(evaluation)
    if candidate_scan_policy is not None:
        samples["candidate_scan_policy"] = candidate_scan_policy
    if not samples["samples"]:
        raise WorkflowError("goldset_samples_empty", "No source-bound semantic spans qualify for annotation.")
    return samples


def _blind_instructions_v11() -> dict[str, Any]:
    return {
        "review": (
            "Read the complete text for each sample. Identify the actor, action, objects and the qualifiers attached "
            "to each object. For paired text, compare those relationships across both languages, including across "
            "line breaks. For source-only text, use the supplied source locator and the original page when available. "
            "The highlighted span is a review lead, not a finding."
        ),
        "categories": {
            "number": "Compare the value, sign, range and bound to the value for the same quantity.",
            "unit": "Check the unit symbol, prefix and scale for the corresponding quantity, including duplicated symbols.",
            "negation": "Check whether each prohibition or negative applies to the same action and object.",
            "condition": "Check which trigger, exception or alternative governs each obligation.",
            "safety": "Compare who or what each safeguard covers. Map every coordinated object to its own qualifier "
                      "and verify whether the requirement applies separately or only when the conditions coincide.",
        },
        "reporting": (
            "Return every sample_id once with a findings list for its assigned category. Use an empty list when "
            "the evidence supports no discrepancy in that category. For each discrepancy quote the shortest complete "
            "span that shows it on each side. For a single incorrect value or unit, quote the affected token. Use "
            "Unicode code-point offsets, zero-based start and exclusive end. Preserve exact characters. A source-only "
            "finding has a null translation_span."
        ),
    }


def _frozen_documents(samples: dict[str, Any], annotations: dict[str, Any],
                      freeze_request: dict[str, Any]) -> dict[str, dict[str, Any]]:
    test_only = freeze_request["test_only"]
    signature = _sha(canonical_json(samples))
    if samples["test_only"] and not test_only:
        raise WorkflowError("test_only_upgrade_forbidden", "Synthetic or test-only sample lineage cannot be frozen as actual H1.")
    if annotations["samples_sha256"] != signature or annotations["test_only"] != test_only:
        raise WorkflowError("annotation_input_mismatch", "Annotations must match the exported samples and evidence mode.")
    valid_ids = {item["sample_id"] for item in samples["samples"]}
    answer_ids = [item["sample_id"] for item in annotations["answers"]]
    if len(answer_ids) != len(set(answer_ids)) or set(answer_ids) != valid_ids:
        raise WorkflowError("annotation_coverage_invalid", "Each exported sample must have exactly one annotation.")
    if not test_only and not annotations["human_confirmed"]:
        raise WorkflowError("human_confirmation_missing", "A non-test goldset requires explicit user confirmation.")
    sample_by_id = {item["sample_id"]: item for item in samples["samples"]}
    for answer in annotations["answers"]:
        sample = sample_by_id[answer["sample_id"]]
        if answer["uncertain"] and answer["expected_findings"]:
            raise WorkflowError("uncertain_annotation_invalid", "Uncertain samples cannot carry definite expected findings.")
        for finding in answer["expected_findings"]:
            if (finding["category"] != sample["category"] or
                    not _span(finding["source_span"]) or
                    finding["source_span"]["end"] > len(sample["source_text"]) or
                    sample["source_text"][finding["source_span"]["start"]:finding["source_span"]["end"]] != finding["source_span"]["quote"]):
                raise WorkflowError("annotation_span_mismatch", "Expected findings must use exact spans within the annotated source and translation text.")
            translation_span = finding["translation_span"]
            if sample["translation_required"]:
                if (not _span(translation_span) or translation_span["end"] > len(sample["translation_text"]) or
                        sample["translation_text"][translation_span["start"]:translation_span["end"]] != translation_span["quote"]):
                    raise WorkflowError("annotation_span_mismatch", "Expected findings must bind exact translation spans for paired samples.")
            elif translation_span is not None:
                raise WorkflowError("annotation_span_mismatch", "Source-only findings must not invent translation spans.")
    answer_doc = {"schema_version": "1.0", "samples_sha256": signature,
        "human_confirmed": bool(annotations["human_confirmed"] and not test_only),
        "evidence_kind": "test_only" if test_only else "actual", "test_only": test_only,
        "answers": annotations["answers"]}
    answer_doc.update(_evaluation_metadata(samples))
    if not test_only:
        answer_doc["confirmation"] = annotations["confirmation"]
    prompt_version = freeze_request.get("prompt_version", "goldset-1.0")
    blind = {"schema_version": "1.0", "task_id": freeze_request["task_id"], "task_kind": "semantic_review", "prompt_version": prompt_version,
        "job_id": samples["job_id"], "input_identity": samples["input_identity"],
        "source_sha256": samples["source_sha256"], "input_kind": samples["input_kind"],
        "execution_kind": samples["execution_kind"], "source_execution_kind": samples["source_execution_kind"],
        "model_execution_kind": samples["model_execution_kind"],
        "requirements_execution_kind": samples["requirements_execution_kind"],
        "requirements_source_execution_kind": samples["requirements_source_execution_kind"],
        "requirements_model_execution_kind": samples["requirements_model_execution_kind"],
        "requirements_evidence_kind": samples["requirements_evidence_kind"], "evidence_kind": samples["evidence_kind"],
        "source_mode": samples["source_mode"],
        "producer": samples["producer"], "expected_producer": freeze_request["expected_producer"],
        "allow_controlled_test": freeze_request["allow_controlled_test"],
        "request_sha256": "", "input_sha256": "", "samples_sha256": signature, "test_only": bool(samples["test_only"] or test_only),
        "samples": [{k: v for k, v in item.items() if k != "uncertain"} for item in samples["samples"]]}
    blind.update(_evaluation_metadata(samples))
    if prompt_version == "goldset-1.1":
        blind["instructions"] = _blind_instructions_v11()
    if "candidate_scan_policy" in samples:
        blind["candidate_scan_policy"] = samples["candidate_scan_policy"]
    scope = {key: blind[key] for key in ("job_id", "input_identity", "source_sha256", "samples")}
    blind["input_sha256"] = _sha(canonical_json(scope))
    blind["request_sha256"] = _sha(canonical_json({key: value for key, value in blind.items() if key != "request_sha256"}))
    if "expected_findings" in json.dumps(blind, ensure_ascii=False):
        raise WorkflowError("blind_input_leak", "Blind input cannot contain annotation answer fields.")
    manifest = {"schema_version": "1.0", "human_confirmed": answer_doc["human_confirmed"],
        "test_only": answer_doc["test_only"], "samples_sha256": signature,
        "answers_sha256": _sha(canonical_json(answer_doc)), "sample_count": len(samples["samples"]),
        "input_kind": samples["input_kind"], "execution_kind": samples["execution_kind"],
        "source_execution_kind": samples["source_execution_kind"], "model_execution_kind": samples["model_execution_kind"],
        "requirements_execution_kind": samples["requirements_execution_kind"],
        "requirements_source_execution_kind": samples["requirements_source_execution_kind"],
        "requirements_model_execution_kind": samples["requirements_model_execution_kind"],
        "requirements_evidence_kind": samples["requirements_evidence_kind"],
        "source_mode": samples["source_mode"],
        "evidence_kind": answer_doc["evidence_kind"], "producer": samples["producer"],
        "source_sha256": samples["source_sha256"]}
    manifest.update(_evaluation_metadata(samples))
    if "candidate_scan_policy" in samples:
        manifest["candidate_scan_policy"] = samples["candidate_scan_policy"]
    return {"answers.json": answer_doc, "blind-input.json": blind, "goldset-manifest.json": manifest}


def load_goldset_stage(stage_manifest_path: Path, *, allow_controlled_test: bool = False) -> dict[str, Any]:
    """Typed consumer that reconstructs each goldset stage from its bound inputs."""
    stage = validate_workflow_stage(stage_manifest_path, allow_controlled_test=allow_controlled_test)
    kind = stage["manifest"]["stage_type"]
    roles = {item["role"]: item["path"] for item in stage["manifest"]["inputs"]}

    def require_same_registered_job(other_stage: dict[str, Any]) -> None:
        identity = ("job_id", "input_identity", "standard_id", "edition", "source_sha256")
        if any(stage["manifest"].get(key) != other_stage["manifest"].get(key) for key in identity):
            raise WorkflowError("goldset_identity_mismatch", "Linked goldset stages must belong to the same registered source.")

    if kind == "goldset_export":
        source_only = "semantic_stage_manifest" not in roles
        expected_roles = {"requirements_stage_manifest"} if source_only else {"requirements_stage_manifest", "semantic_stage_manifest"}
        candidate_scan_policy = None
        if "export_request" in roles:
            expected_roles.add("export_request")
        if set(roles) != expected_roles:
            raise WorkflowError("goldset_lineage_invalid", "Goldset export must bind typed requirement evidence and, for paired mode, its semantic stage.")
        if "export_request" in roles:
            export_request = load_workflow_request(Path(roles["export_request"]), "goldset_export_request")
            if (_sha(canonical_json(export_request)) != stage["manifest"]["request_sha256"] or
                    export_request["stage_id"] != stage["manifest"]["stage_id"]):
                raise WorkflowError("goldset_lineage_invalid", "Scan policy request must match the committed export request.")
            if (Path(export_request["manifest_path"]).resolve() != stage["job"]["manifest_path"].resolve() or
                    Path(export_request["requirements_stage_manifest_path"]).resolve() != Path(roles["requirements_stage_manifest"]).resolve() or
                    export_request.get("source_only", False) != source_only or
                    (not source_only and Path(export_request["semantic_stage_manifest_path"]).resolve() != Path(roles["semantic_stage_manifest"]).resolve())):
                raise WorkflowError("goldset_lineage_invalid", "Scan policy request must bind this exact source and typed input stages.")
            candidate_scan_policy = export_request.get("candidate_scan_policy", "ocr_risk_v2")
        req_stage = load_requirements_stage(Path(roles["requirements_stage_manifest"]), allow_controlled_test=allow_controlled_test)
        sem_stage = None if source_only else load_semantic_stage(Path(roles["semantic_stage_manifest"]), allow_controlled_test=allow_controlled_test)
        require_same_registered_job(req_stage["stage"])
        if sem_stage:
            require_same_registered_job(sem_stage["stage"])
        samples = _build_samples(stage["job"], req_stage, sem_stage, source_only=source_only, candidate_scan_policy=candidate_scan_policy)
        task = {"schema_version": "1.0", "samples_sha256": _sha(canonical_json(samples)),
            "samples": [{k: v for k, v in item.items() if k != "uncertain"} for item in samples["samples"]],
            "categories": list(CATEGORIES), "instructions": "Review exact source spans; translation is unavailable, so record source findings or mark uncertain." if source_only else "Review each exact source/translation span; record expected findings or mark uncertain."}
        preview = "# Goldset annotation task\n\n" + "\n".join(
            f"- {item['sample_id']} [{item['category']}] source={item['source_span']['quote']!r}" +
            ("" if item["translation_span"] is None else f"; translation={item['translation_span']['quote']!r}")
            for item in samples["samples"]) + "\n"
        task.update(_evaluation_metadata(samples))
        validate_workflow_document(task, "goldset_annotation_task")
        if (load_workflow_request(stage["output_paths"]["samples.json"], "goldset_samples") != samples or
                load_workflow_request(stage["output_paths"]["annotation-task.json"], "goldset_annotation_task") != task or
                stage["output_paths"]["preview.md"].read_text(encoding="utf-8") != preview):
            raise WorkflowError("goldset_recomputation_mismatch", "Exported samples, task or preview differ from typed upstream evidence.")
        return {"stage": stage, "samples": samples, "annotation_task": task, "input_kind": samples["input_kind"],
            "execution_kind": samples["execution_kind"], "test_only": samples["test_only"],
            "evidence_kind": samples["evidence_kind"]}
    if kind == "goldset_freeze":
        if set(roles) != {"export_stage_manifest", "annotations", "freeze_request"}:
            raise WorkflowError("goldset_lineage_invalid", "Goldset freeze must bind its export, user annotations and freeze request.")
        exported = load_goldset_stage(Path(roles["export_stage_manifest"]), allow_controlled_test=allow_controlled_test)
        require_same_registered_job(exported["stage"])
        request = load_workflow_request(resolve_local_path(roles["freeze_request"], require_exists=True), "goldset_freeze_request")
        if (_sha(canonical_json(request)) != stage["manifest"]["request_sha256"] or
                request["stage_id"] != stage["manifest"]["stage_id"]):
            raise WorkflowError("goldset_lineage_invalid", "Freeze request does not match its committed stage identity and hash.")
        annotations = load_workflow_request(resolve_local_path(roles["annotations"], require_exists=True), "goldset_annotations")
        documents = _frozen_documents(exported["samples"], annotations, request)
        for name, document in documents.items():
            validate_workflow_document(document, {"answers.json": "goldset_answers", "blind-input.json": "goldset_blind_input",
                "goldset-manifest.json": "goldset_manifest"}[name])
            if stage["output_paths"][name].read_bytes() != canonical_json(document):
                raise WorkflowError("frozen_goldset_changed", "Frozen goldset differs from the export, annotation or freeze request.")
        return {"stage": stage, **documents, "samples": exported["samples"],
            "input_kind": exported["input_kind"], "execution_kind": documents["blind-input.json"]["execution_kind"],
            "test_only": documents["goldset-manifest.json"]["test_only"],
            "evidence_kind": documents["goldset-manifest.json"]["evidence_kind"]}
    if kind == "goldset_evaluate":
        if set(roles) != {"freeze_stage_manifest", "result"}:
            raise WorkflowError("goldset_lineage_invalid", "Goldset evaluation must bind exactly its frozen goldset and model result.")
        frozen = load_goldset_stage(Path(roles["freeze_stage_manifest"]), allow_controlled_test=allow_controlled_test)
        require_same_registered_job(frozen["stage"])
        blind = frozen["blind-input.json"]
        if any(blind.get(key) != stage["manifest"].get(key) for key in ("job_id", "input_identity", "source_sha256")):
            raise WorkflowError("goldset_identity_mismatch", "Evaluation result must use the exact registered source frozen in this job.")
        result = load_workflow_request(resolve_local_path(roles["result"], require_exists=True), "goldset_result")
        if result["task_id"] != blind["task_id"] or result["task_kind"] != "semantic_review":
            raise WorkflowError("evaluation_task_mismatch", "Model result does not belong to this frozen blind task.")
        has_trace = validate_task_execution(blind, result, None)
        score = score_goldset_results(blind["samples"], frozen["answers.json"]["answers"],
            result["result"]["samples"], execution_evidence=has_trace)
        report = {"schema_version": "1.0", **score, "execution_evidence": "bound" if has_trace else "missing",
            "test_only": bool(blind["test_only"] or result["producer"]["execution_kind"] == "controlled_test"),
            "input_kind": blind["input_kind"], "source_execution_kind": blind["source_execution_kind"],
            "requirements_execution_kind": blind["requirements_execution_kind"],
            "requirements_source_execution_kind": blind["requirements_source_execution_kind"],
            "requirements_model_execution_kind": blind["requirements_model_execution_kind"],
            "requirements_evidence_kind": blind["requirements_evidence_kind"],
            "source_mode": blind["source_mode"],
            "model_execution_kind": result["producer"]["execution_kind"],
            "execution_kind": "controlled_test" if "controlled_test" in {blind["execution_kind"], result["producer"]["execution_kind"]} else "actual_local",
            "evidence_kind": "test_only" if blind["test_only"] or result["producer"]["execution_kind"] == "controlled_test" else "actual"}
        report.update(_evaluation_metadata(blind))
        if "candidate_scan_policy" in blind:
            report["candidate_scan_policy"] = blind["candidate_scan_policy"]
        validate_workflow_document(report, "goldset_evaluation_report")
        saved = load_workflow_request(stage["output_paths"]["evaluation-report.json"], "goldset_evaluation_report")
        if saved != report:
            raise WorkflowError("evaluation_recomputation_mismatch", "Evaluation report differs from frozen answers, blind task and bound result.")
        return {"stage": stage, "report": report, "samples": blind["samples"], "input_kind": report["input_kind"],
            "execution_kind": report["execution_kind"], "test_only": report["test_only"], "evidence_kind": report["evidence_kind"]}
    raise WorkflowError("goldset_stage_type_invalid", "Stage is not a goldset export, freeze or evaluation stage.")


def score_goldset_results(samples: list[dict[str, Any]], answers: list[dict[str, Any]],
                          predictions: list[dict[str, Any]], *, execution_evidence: bool) -> dict[str, Any]:
    """Score exact sample/category/span matches while excluding uncertain samples completely."""
    _validate_prediction_spans(samples, predictions)
    sample_rows = {row["sample_id"]: row for row in samples}
    answer_rows = {row["sample_id"]: row for row in answers}
    result_ids = [row["sample_id"] for row in predictions]
    if len(result_ids) != len(set(result_ids)) or not set(result_ids) <= set(sample_rows):
        raise WorkflowError("evaluation_samples_invalid", "Result samples must be unique and belong to the blind task.")
    if set(answer_rows) != set(sample_rows) or len(answer_rows) != len(answers):
        raise WorkflowError("evaluation_answers_invalid", "Frozen answers must contain exactly one row per blind sample.")
    result_rows = {row["sample_id"]: row.get("findings", []) for row in predictions}
    per_category: dict[str, dict[str, Any]] = {category: {"TP": 0, "FN": 0, "FP": 0, "denominator": 0,
        "positive_sample_count": 0, "evaluable_sample_count": 0, "negative_sample_count": 0,
        "uncertain_count": 0, "missed_finding_ids": [], "missed_findings": [],
        "recall_status": "insufficient_evidence"}
        for category in CATEGORIES}
    if execution_evidence:
        for sample_id, sample in sample_rows.items():
            answer = answer_rows[sample_id]
            category = sample["category"]
            bucket = per_category[category]
            if answer["uncertain"]:
                bucket["uncertain_count"] += 1
                continue
            bucket["evaluable_sample_count"] += 1
            expected = answer["expected_findings"]
            predicted_raw = result_rows.get(sample_id, [])
            predicted = {(item["category"], canonical_json(item["source_span"]), canonical_json(item["translation_span"])) for item in predicted_raw}
            expected_set = {(item["category"], canonical_json(item["source_span"]), canonical_json(item["translation_span"])) for item in expected}
            bucket["positive_sample_count"] += int(bool(expected_set))
            bucket["negative_sample_count"] += int(not expected_set)
            bucket["denominator"] += len(expected_set)
            for finding in expected_set:
                if finding in predicted:
                    bucket["TP"] += 1
                else:
                    bucket["FN"] += 1
                    missed = {"sample_id": sample_id, "finding": {"category": finding[0],
                        "source_span": json.loads(finding[1]), "translation_span": json.loads(finding[2])}}
                    finding_id = "MISS-" + _sha(canonical_json(missed))[:20]
                    bucket["missed_finding_ids"].append(finding_id)
                    bucket["missed_findings"].append({"finding_id": finding_id, "sample_id": sample_id,
                        "category": finding[0], "source_span": missed["finding"]["source_span"],
                        "translation_span": missed["finding"]["translation_span"]})
            for finding in predicted - expected_set:
                if finding[0] in per_category:
                    per_category[finding[0]]["FP"] += 1
        for bucket in per_category.values():
            if bucket["denominator"]:
                bucket["recall_status"] = "evaluable"
    sufficient = execution_evidence and any(item["evaluable_sample_count"] for item in per_category.values())
    return {"status": "scored" if sufficient else "insufficient_evidence", "per_category": per_category,
        "TP": sum(x["TP"] for x in per_category.values()), "FN": sum(x["FN"] for x in per_category.values()),
        "FP": sum(x["FP"] for x in per_category.values()), "denominator": sum(x["denominator"] for x in per_category.values()),
        "evaluable_sample_count": sum(x["evaluable_sample_count"] for x in per_category.values()),
        "negative_sample_count": sum(x["negative_sample_count"] for x in per_category.values()),
        "uncertain_count": sum(x["uncertain_count"] for x in per_category.values()),
        "missed_finding_ids": [missed for x in per_category.values() for missed in x["missed_finding_ids"]],
        "missed_findings": [finding for x in per_category.values() for finding in x["missed_findings"]]}


def _validate_prediction_spans(samples: list[dict[str, Any]], predictions: list[dict[str, Any]]) -> None:
    sample_rows = {row["sample_id"]: row for row in samples}
    for prediction in predictions:
        sample = sample_rows.get(prediction["sample_id"])
        if sample is None:
            raise WorkflowError("evaluation_samples_invalid", "Model findings must reference a sample in the blind task.")
        for finding in prediction["findings"]:
            source_span = finding["source_span"]
            source_text = sample["source_text"]
            if (not _span(source_span) or source_span["end"] > len(source_text) or
                    source_text[source_span["start"]:source_span["end"]] != source_span["quote"]):
                raise WorkflowError("evaluation_span_invalid", "Model source spans must exactly match the bound source text.")
            translation_span = finding["translation_span"]
            if sample["translation_required"]:
                translation_text = sample["translation_text"]
                if (not _span(translation_span) or translation_span["end"] > len(translation_text) or
                        translation_text[translation_span["start"]:translation_span["end"]] != translation_span["quote"]):
                    raise WorkflowError("evaluation_span_invalid", "Model translation spans must exactly match the bound translation text.")
            elif translation_span is not None:
                raise WorkflowError("evaluation_span_invalid", "Source-only model findings must not contain translation spans.")


def _export(request_path: Path) -> int:
    req = load_workflow_request(request_path, "goldset_export_request")
    job = validate_workflow_job(Path(req["manifest_path"]))
    req_stage = load_requirements_stage(Path(req["requirements_stage_manifest_path"]), allow_controlled_test=req["allow_controlled_test"])
    source_only = req.get("source_only", False)
    semantic_path = req.get("semantic_stage_manifest_path")
    if source_only == bool(semantic_path):
        raise WorkflowError("goldset_lineage_invalid", "Source-only exports omit a semantic stage; paired exports require one.")
    if source_only:
        sem_stage = None
    else:
        assert semantic_path is not None
        sem_stage = load_semantic_stage(Path(semantic_path), allow_controlled_test=req["allow_controlled_test"])
    samples = _build_samples(job, req_stage, sem_stage, source_only=source_only, candidate_scan_policy=req.get("candidate_scan_policy", "ocr_risk_v2" if sem_stage and sem_stage.get("evaluation_only") else None))
    task = {"schema_version": "1.0", "samples_sha256": _sha(canonical_json(samples)),
        "samples": [{k: v for k, v in item.items() if k != "uncertain"} for item in samples["samples"]],
        "categories": list(CATEGORIES), "instructions": "Review exact source spans; translation is unavailable, so record source findings or mark uncertain." if source_only else "Review each exact source/translation span; record expected findings or mark uncertain."}
    preview = "# Goldset annotation task\n\n" + "\n".join(
        f"- {item['sample_id']} [{item['category']}] source={item['source_span']['quote']!r}" +
        ("" if item["translation_span"] is None else f"; translation={item['translation_span']['quote']!r}")
        for item in samples["samples"]) + "\n"
    validate_workflow_document(samples, "goldset_samples")
    task.update(_evaluation_metadata(samples))
    validate_workflow_document(task, "goldset_annotation_task")
    stage_id = req["stage_id"]
    out = {"annotation-task.json": canonical_json(task), "samples.json": canonical_json(samples), "preview.md": preview.encode("utf-8")}
    inputs = [{"role": "requirements_stage_manifest", "path": str(Path(req["requirements_stage_manifest_path"]).resolve()), "sha256": hash_file(Path(req["requirements_stage_manifest_path"]))}]
    if not source_only:
        assert semantic_path is not None
        inputs.append({"role": "semantic_stage_manifest", "path": str(Path(semantic_path).resolve()), "sha256": hash_file(Path(semantic_path))})
    if "candidate_scan_policy" in samples:
        inputs.append({"role": "export_request", "path": str(request_path.resolve()), "sha256": hash_file(request_path)})
    outputs = [{"path": name, "sha256": _sha(value)} for name, value in sorted(out.items())]
    record = build_workflow_stage_record(job=job, stage_id=stage_id, stage_type="goldset_export", request=req, inputs=inputs, outputs=outputs)
    made = commit_workflow_stage(stage_dir=resolve_workflow_stage_directory(job, stage_id), record=record, output_bytes=out)
    load_goldset_stage(resolve_workflow_stage_directory(job, stage_id) / "stage-manifest.json",
        allow_controlled_test=req["allow_controlled_test"])
    return _response("complete", "exported" if made else "idempotent", [*out, "stage-manifest.json"])


def _freeze(request_path: Path) -> int:
    req = load_workflow_request(request_path, "goldset_freeze_request")
    job = validate_workflow_job(Path(req["manifest_path"]))
    exp = validate_workflow_stage(Path(req["export_stage_manifest_path"]), expected_stage_type="goldset_export", allow_controlled_test=req["test_only"])
    samples = load_workflow_request(exp["output_paths"]["samples.json"], "goldset_samples")
    task = load_workflow_request(exp["output_paths"]["annotation-task.json"], "goldset_annotation_task")
    if task["samples_sha256"] != _sha(canonical_json(samples)):
        raise WorkflowError("samples_hash_mismatch", "Annotation task and sample set differ.")
    if (samples["job_id"], samples["input_identity"], samples["source_sha256"]) != (job["manifest"]["job_id"], job["manifest"]["input_identity"], job["manifest"]["source_sha256"]):
        raise WorkflowError("goldset_identity_mismatch", "Exported sample set is not bound to the requested job and source.")
    if load_goldset_stage(Path(req["export_stage_manifest_path"]), allow_controlled_test=req["test_only"])["samples"] != samples:
        raise WorkflowError("samples_recomputation_mismatch", "Exported samples differ from current typed requirement and semantic evidence.")
    annotation_path = resolve_local_path(req["annotations_path"], require_exists=True)
    annotations = load_workflow_request(annotation_path, "goldset_annotations")
    documents = _frozen_documents(samples, annotations, req)
    for prior_path in (job["job_dir"] / "workflow-stages").glob("*/stage-manifest.json"):
        if prior_path.parent.name == req["stage_id"]:
            continue
        try:
            prior_record = load_json(prior_path)
        except (OSError, ValueError, ContractError):
            continue
        if prior_record.get("stage_type") != "goldset_freeze":
            continue
        prior = validate_workflow_stage(prior_path, expected_stage_type="goldset_freeze",
            allow_controlled_test=req["allow_controlled_test"])
        prior_blind = load_workflow_request(prior["output_paths"]["blind-input.json"], "goldset_blind_input")
        if prior_blind["task_id"] == req["task_id"]:
            raise WorkflowError("goldset_task_replay", "A blind task_id can be frozen only once; use a new task_id after a new export.")
    answer_doc, blind, manifest = documents["answers.json"], documents["blind-input.json"], documents["goldset-manifest.json"]
    for name, value in (("goldset_answers", answer_doc), ("goldset_blind_input", blind), ("goldset_manifest", manifest)):
        validate_workflow_document(value, name)
    out = {name: canonical_json(value) for name, value in documents.items()}
    inputs = [{"role": "export_stage_manifest", "path": str(Path(req["export_stage_manifest_path"]).resolve()), "sha256": hash_file(Path(req["export_stage_manifest_path"]))},
        {"role": "annotations", "path": str(annotation_path), "sha256": hash_file(annotation_path)},
        {"role": "freeze_request", "path": str(request_path.resolve()), "sha256": hash_file(request_path)}]
    record = build_workflow_stage_record(job=job, stage_id=req["stage_id"], stage_type="goldset_freeze", request=req,
        inputs=inputs, outputs=[{"path": name, "sha256": _sha(value)} for name, value in sorted(out.items())])
    made = commit_workflow_stage(stage_dir=resolve_workflow_stage_directory(job, req["stage_id"]), record=record, output_bytes=out)
    load_goldset_stage(resolve_workflow_stage_directory(job, req["stage_id"]) / "stage-manifest.json",
        allow_controlled_test=req["allow_controlled_test"])
    return _response("complete", "frozen_test_only" if req["test_only"] else "human_confirmed", [*out, "stage-manifest.json"])


def _evaluate(request_path: Path) -> int:
    req = load_workflow_request(request_path, "goldset_evaluate_request")
    job = validate_workflow_job(Path(req["manifest_path"]))
    frozen = validate_workflow_stage(Path(req["freeze_stage_manifest_path"]), expected_stage_type="goldset_freeze", allow_controlled_test=req["allow_controlled_test"])
    blind = load_workflow_request(frozen["output_paths"]["blind-input.json"], "goldset_blind_input")
    answers = load_workflow_request(frozen["output_paths"]["answers.json"], "goldset_answers")
    manifest = load_workflow_request(frozen["output_paths"]["goldset-manifest.json"], "goldset_manifest")
    if manifest["answers_sha256"] != _sha(canonical_json(answers)) or manifest["samples_sha256"] != blind["samples_sha256"] or answers["samples_sha256"] != blind["samples_sha256"]:
        raise WorkflowError("frozen_goldset_changed", "Frozen samples or answers fail their committed hashes.")
    freeze_roles = {item["role"]: item["path"] for item in frozen["manifest"]["inputs"]}
    export_stage = validate_workflow_stage(Path(freeze_roles["export_stage_manifest"]), expected_stage_type="goldset_export",
        allow_controlled_test=req["allow_controlled_test"])
    recomputed_samples = load_goldset_stage(Path(freeze_roles["export_stage_manifest"]), allow_controlled_test=req["allow_controlled_test"])["samples"]
    stored_samples = load_workflow_request(export_stage["output_paths"]["samples.json"], "goldset_samples")
    if recomputed_samples != stored_samples:
        raise WorkflowError("frozen_goldset_changed", "Exported samples differ from current typed source, requirement and semantic evidence.")
    freeze_request_path = resolve_local_path(freeze_roles["freeze_request"], require_exists=True)
    freeze_request = load_workflow_request(freeze_request_path, "goldset_freeze_request")
    if _sha(canonical_json(freeze_request)) != frozen["manifest"]["request_sha256"]:
        raise WorkflowError("frozen_goldset_changed", "Freeze stage request differs from its committed request hash.")
    annotation_path = resolve_local_path(freeze_roles["annotations"], require_exists=True)
    annotations = load_workflow_request(annotation_path, "goldset_annotations")
    recomputed_docs = _frozen_documents(stored_samples, annotations, freeze_request)
    for name, value in recomputed_docs.items():
        if canonical_json(value) != frozen["output_paths"][name].read_bytes():
            raise WorkflowError("frozen_goldset_changed", "Frozen answers, blind input or manifest differ from their user annotations and samples.")
    task = blind
    scope = {key: task[key] for key in ("job_id", "input_identity", "source_sha256", "samples")}
    expected_task_request = _sha(canonical_json({key: value for key, value in task.items() if key != "request_sha256"}))
    if _sha(canonical_json(scope)) != task["input_sha256"] or expected_task_request != task["request_sha256"]:
        raise WorkflowError("blind_task_integrity_error", "Blind task input or request hash fails recomputation.")
    if (blind["job_id"], blind["input_identity"], blind["source_sha256"]) != (job["manifest"]["job_id"], job["manifest"]["input_identity"], job["manifest"]["source_sha256"]):
        raise WorkflowError("goldset_identity_mismatch", "Frozen blind input belongs to a different job or registered source.")
    result_path = resolve_local_path(req["result_path"], require_exists=True)
    result = load_workflow_request(result_path, "goldset_result")
    if result["task_id"] != task["task_id"] or result["task_kind"] != "semantic_review":
        raise WorkflowError("evaluation_task_mismatch", "Model result must match the exported semantic task.")
    for prior_path in (job["job_dir"] / "workflow-stages").glob("*/stage-manifest.json"):
        if prior_path.parent.name == req["stage_id"]:
            continue
        try:
            prior_record = load_json(prior_path)
        except (OSError, ValueError, ContractError):
            continue
        if prior_record.get("stage_type") != "goldset_evaluate":
            continue
        prior = validate_workflow_stage(prior_path, expected_stage_type="goldset_evaluate",
            allow_controlled_test=req["allow_controlled_test"])
        prior_roles = {item["role"]: item["path"] for item in prior["manifest"]["inputs"]}
        prior_result = load_workflow_request(resolve_local_path(prior_roles["result"], require_exists=True), "goldset_result")
        if prior_result["task_id"] == result["task_id"]:
            raise WorkflowError("goldset_task_replay", "A blind task result can be evaluated only once; export a new task for a new run.")
    has_trace = validate_task_execution(task, result, None)
    task_samples = {sample["sample_id"]: sample for sample in task["samples"]}
    for sample in blind["samples"]:
        submitted = task_samples.get(sample["sample_id"])
        if submitted != sample:
            raise WorkflowError("goldset_sample_stale", "Blind task and frozen samples differ.")
    score = score_goldset_results(blind["samples"], answers["answers"], result["result"]["samples"], execution_evidence=has_trace)
    report = {"schema_version": "1.0", **score,
        "execution_evidence": "bound" if has_trace else "missing", "test_only": bool(blind["test_only"] or task["test_only"]),
        "input_kind": blind["input_kind"], "source_execution_kind": blind["source_execution_kind"],
        "requirements_execution_kind": blind["requirements_execution_kind"],
        "requirements_source_execution_kind": blind["requirements_source_execution_kind"],
        "requirements_model_execution_kind": blind["requirements_model_execution_kind"],
        "requirements_evidence_kind": blind["requirements_evidence_kind"],
        "source_mode": blind["source_mode"],
        "model_execution_kind": result["producer"]["execution_kind"], "execution_kind": "controlled_test" if "controlled_test" in {blind["execution_kind"], result["producer"]["execution_kind"]} else "actual_local",
        "evidence_kind": "test_only" if blind["test_only"] or result["producer"]["execution_kind"] == "controlled_test" else "actual",
    }
    report.update(_evaluation_metadata(blind))
    if "candidate_scan_policy" in blind:
        report["candidate_scan_policy"] = blind["candidate_scan_policy"]
    validate_workflow_document(report, "goldset_evaluation_report")
    out = {"evaluation-report.json": canonical_json(report)}
    inputs = [{"role": "freeze_stage_manifest", "path": str(Path(req["freeze_stage_manifest_path"]).resolve()), "sha256": hash_file(Path(req["freeze_stage_manifest_path"]))},
        {"role": "result", "path": str(result_path), "sha256": hash_file(result_path)}]
    record = build_workflow_stage_record(job=job, stage_id=req["stage_id"], stage_type="goldset_evaluate", request=req,
        inputs=inputs, outputs=[{"path": name, "sha256": _sha(value)} for name, value in out.items()])
    made = commit_workflow_stage(stage_dir=resolve_workflow_stage_directory(job, req["stage_id"]), record=record, output_bytes=out)
    load_goldset_stage(resolve_workflow_stage_directory(job, req["stage_id"]) / "stage-manifest.json",
        allow_controlled_test=req["allow_controlled_test"])
    return _response("complete" if score["status"] == "scored" else "blocked",
        "evaluated" if score["status"] == "scored" else "insufficient_evidence", [*out, "stage-manifest.json"])


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "freeze", "evaluate"):
        child = subs.add_parser(name)
        child.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        path = resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd() / args.request), require_exists=True)
        return {"export": _export, "freeze": _freeze, "evaluate": _evaluate}[args.command](path)
    except WorkflowError as error:
        return _response("conflict" if error.code in {"stage_conflict", "stage_input_changed", "stale_task", "frozen_goldset_changed", "goldset_task_replay"} else "blocked" if error.code in {"controlled_test_forbidden", "goldset_samples_empty"} else "rejected", error.code)
    except ContractError as error:
        return _response("rejected", error.code)
    except (OSError, ValueError, KeyError, TypeError):
        return _response("rejected", "filesystem_or_manifest_error")


if __name__ == "__main__":
    raise SystemExit(main())
