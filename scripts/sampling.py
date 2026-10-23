"""Build a reproducible, source-bound review sample from validated workflow stages."""

from __future__ import annotations

import argparse
import hashlib
import math
import re
from pathlib import Path
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path
from json_io import configure_utf8_output
from source_contract import validate_stage
from workflow_contract import (WorkflowError, build_workflow_stage_record, commit_workflow_stage,
    load_workflow_request, resolve_workflow_stage_directory, validate_workflow_document,
    validate_workflow_job, validate_workflow_stage)

EXIT = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}
RISK = {"ordinary": 0, "unknown": 1, "engineering": 2, "safety_critical": 3}
REQUEST_REQUIRED = {"schema_version", "manifest_path", "stage_id", "stage_kind", "seed",
                    "candidate_stage_manifest_path", "source_review_stage_manifest_path", "allow_controlled_test"}
REQUEST_OPTIONAL = {"articles_stage_manifest_path", "requirements_stage_manifest_paths", "semantic_stage_manifest_paths", "risk_overrides"}
OUTPUTS = ("sampling-plan.json", "review-material.md")


def _response(status: str, code: str, outputs: list[str] | None = None, message: str | None = None) -> int:
    import json
    print(json.dumps({"status": status, "code": code, "output_files": outputs or [],
                      "next_steps": [] if status == "complete" else [message or "Review the bound stage inputs and retry with a new stage_id."]},
                     ensure_ascii=False, sort_keys=True))
    return EXIT[status]


def _request(path: Path) -> dict[str, Any]:
    value = load_workflow_request(path, "sampling_request")
    keys = set(value)
    if not REQUEST_REQUIRED <= keys or keys - REQUEST_REQUIRED - REQUEST_OPTIONAL:
        raise WorkflowError("invalid_request_fields", "Sampling request fields do not match schema 1.0.")
    if value.get("schema_version") != "1.0" or value.get("stage_kind") not in {"source", "translation"}:
        raise WorkflowError("invalid_request", "schema_version or stage_kind is invalid.")
    for key in REQUEST_REQUIRED - {"schema_version", "allow_controlled_test", "stage_kind"}:
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise WorkflowError("invalid_request", f"{key} must be a non-empty string.")
    if not isinstance(value.get("allow_controlled_test"), bool):
        raise WorkflowError("invalid_request", "allow_controlled_test must be boolean.")
    for key in ("articles_stage_manifest_path",):
        if key in value and (not isinstance(value[key], str) or not value[key].strip()):
            raise WorkflowError("invalid_request", f"{key} must be a non-empty string when present.")
    if "requirements_stage_manifest_paths" in value and (not isinstance(value["requirements_stage_manifest_paths"], list)
            or any(not isinstance(item, str) or not item.strip() for item in value["requirements_stage_manifest_paths"])):
        raise WorkflowError("invalid_request", "requirements_stage_manifest_paths must be an array of paths.")
    if "semantic_stage_manifest_paths" in value and (not isinstance(value["semantic_stage_manifest_paths"], list)
            or any(not isinstance(item, str) or not item.strip() for item in value["semantic_stage_manifest_paths"])):
        raise WorkflowError("invalid_request", "semantic_stage_manifest_paths must be an array of paths.")
    return value


def _source_inputs(request: dict[str, Any]) -> dict[str, Any]:
    from source_review import load_review_stage

    job = validate_workflow_job(Path(request["manifest_path"]))
    candidate_path = resolve_local_path(request["candidate_stage_manifest_path"], require_exists=True)
    candidate_stage = validate_stage(candidate_path)
    if candidate_stage["manifest"].get("stage_type") not in {"source_text", "source_ocr"}:
        raise WorkflowError("wrong_candidate_stage", "Sampling requires a validated source candidate stage.")
    candidate = load_json(candidate_stage["output_paths"]["candidates.json"])
    if candidate.get("input_kind") == "user_provided" and candidate.get("producer", {}).get("execution_kind") == "controlled_test":
        raise WorkflowError("controlled_test_forbidden", "Controlled-test execution cannot be combined with user-provided source evidence.")
    if any(candidate.get(key) != job["manifest"].get(key) for key in ("job_id", "input_identity", "standard_id", "edition")) or candidate.get("source", {}).get("sha256") != job["manifest"]["source_sha256"]:
        raise WorkflowError("sampling_identity_mismatch", "Candidate source differs from the registered job.")
    review_path = resolve_local_path(request["source_review_stage_manifest_path"], require_exists=True)
    review = load_review_stage(review_path)
    roles = {item["role"]: item["path"] for item in review["manifest"]["inputs"]}
    bound_candidate = roles.get("candidate_stage_manifest")
    if not bound_candidate or resolve_local_path(bound_candidate, require_exists=True) != candidate_path:
        raise WorkflowError("review_candidate_mismatch", "Validated source review must bind the supplied candidate stage.")
    if any(review["coverage_report"].get(key) != job["manifest"].get(key) for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256")):
        raise WorkflowError("sampling_identity_mismatch", "Source review belongs to a different job.")
    risk_tiers: dict[str, str] = {}
    risk_path = roles.get("risk_map")
    if risk_path:
        risk_map = load_json(resolve_local_path(risk_path, require_exists=True))
        if risk_map.get("schema_version") != "1.0" or risk_map.get("source_sha256") != job["manifest"]["source_sha256"]:
            raise WorkflowError("risk_map_invalid", "Bound source risk map identity is invalid.")
        for row in risk_map.get("blocks", []):
            if row.get("block_id") in risk_tiers:
                raise WorkflowError("risk_map_invalid", "Bound source risk map contains duplicate block IDs.")
            risk_tiers[row["block_id"]] = row["risk_tier"]
    blocks = {row["block_id"]: row for row in candidate["blocks"]}
    if not set(risk_tiers) <= blocks.keys():
        raise WorkflowError("risk_map_invalid", "Bound source risk map references blocks outside the candidate.")
    return {"job": job, "candidate": candidate, "candidate_path": candidate_path,
            "review": review, "review_path": review_path, "risk_tiers": risk_tiers, "blocks": blocks,
            "evidence":{"input_kind":candidate["input_kind"],
                "execution_kind":candidate["producer"]["execution_kind"],
                "test_only":candidate["input_kind"] == "synthetic" or candidate["producer"]["execution_kind"] == "controlled_test"}}


def _note_evidence(data: dict[str, Any], *, input_kind: str, execution_kind: str, test_only: bool) -> None:
    evidence = data["evidence"]
    if input_kind not in {"synthetic", "user_provided"} or execution_kind not in {"actual_local", "controlled_test"}:
        raise WorkflowError("sampling_evidence_invalid", "Upstream stage input and execution evidence must be explicit.")
    if input_kind != evidence["input_kind"]:
        raise WorkflowError("sampling_input_kind_mismatch", "Sampling dependencies mix synthetic and user-provided inputs.")
    if input_kind == "user_provided" and execution_kind == "controlled_test":
        raise WorkflowError("controlled_test_forbidden", "Controlled-test execution cannot be combined with user-provided evidence.")
    evidence["execution_kind"] = "controlled_test" if execution_kind == "controlled_test" else evidence["execution_kind"]
    evidence["test_only"] = bool(evidence["test_only"] or test_only or execution_kind == "controlled_test")


def _semantic_stage(request_path: str, job: dict[str, Any], allow_controlled_test: bool,
                    quality_purpose: str = "ordinary_consume") -> dict[str, Any]:
    try:
        from semantic_review import load_semantic_stage
    except ImportError as error:
        raise WorkflowError("semantic_stage_loader_unavailable", "Semantic risk inputs were supplied, but the semantic stage loader is not available in this integration checkout.") from error
    loaded = load_semantic_stage(resolve_local_path(request_path, require_exists=True),
                                 allow_controlled_test=allow_controlled_test, quality_purpose=quality_purpose)
    report = loaded["report"]
    identity = ("job_id", "input_identity", "standard_id", "edition", "source_sha256")
    if any(report.get(key) != job.get(key) for key in identity):
        raise WorkflowError("sampling_identity_mismatch", "Semantic stage identity differs from the registered source.")
    loaded["input_kind"] = loaded.get("input_kind", report.get("input_kind"))
    if loaded["input_kind"] not in {"synthetic", "user_provided"}:
        raise WorkflowError("sampling_evidence_invalid", "Semantic stage does not expose validated input_kind metadata.")
    producer_kind = loaded.get("execution_kind")
    if producer_kind not in {"codex_task", "controlled_test"}:
        raise WorkflowError("sampling_evidence_invalid", "Semantic stage does not expose a supported validated producer kind.")
    loaded["producer_execution_kind"] = producer_kind
    loaded["execution_kind"] = "actual_local" if producer_kind == "codex_task" else "controlled_test"
    return loaded


def _risk_overrides(request: dict[str, Any], page_map: dict[int, Any]) -> dict[int, str]:
    overrides = request.get("risk_overrides", [])
    if not isinstance(overrides, list):
        raise WorkflowError("risk_override_invalid", "risk_overrides must be an array.")
    result: dict[int, str] = {}
    for row in overrides:
        if (not isinstance(row, dict) or set(row) != {"pdf_page", "risk_tier"}
                or not isinstance(row["pdf_page"], int) or isinstance(row["pdf_page"], bool)
                or row["pdf_page"] not in page_map or row["risk_tier"] not in RISK):
            raise WorkflowError("risk_override_invalid", "Risk overrides require exactly a valid pdf_page and supported risk_tier.")
        page = row["pdf_page"]
        result[page] = max((result.get(page, "ordinary"), row["risk_tier"]), key=lambda tier: RISK[tier])
    return result


def _build_population(request: dict[str, Any], data: dict[str, Any],
                      quality_purpose: str = "ordinary_consume") -> list[dict[str, Any]]:
    candidate, job = data["candidate"], data["job"]["manifest"]
    if request["stage_kind"] == "source":
        page_map = {page["pdf_page"]: page for page in candidate["pages"]}
        if len(page_map) != job["physical_pages"] or set(page_map) != set(range(1, job["physical_pages"] + 1)):
            raise WorkflowError("candidate_pages_incomplete", "Sampling requires every registered physical page, including empty pages.")
        block_map = data["blocks"]
        cards_by_item: dict[int, list[dict[str, Any]]] = {}
        global_cards: list[dict[str, Any]] = []
        for card in data["review"]["cards"]["cards"]:
            if card["status"] != "open":
                continue
            pages = {loc.get("pdf_page") for loc in card["source_locations"] if isinstance(loc.get("pdf_page"), int)}
            pages.update(block_map[bid]["source"]["pdf_page"] for bid in card["affected_block_ids"] if bid in block_map)
            if not pages:
                global_cards.append(card)
            for page in pages:
                cards_by_item.setdefault(page, []).append(card)
        requirements: list[dict[str, Any]] = []
        requirement_global = False
        for path_value in request.get("requirements_stage_manifest_paths", []):
            from requirements_draft import load_requirements_stage
            loaded = load_requirements_stage(resolve_local_path(path_value, require_exists=True),
                                            allow_controlled_test=request["allow_controlled_test"], quality_purpose=quality_purpose)
            if loaded["requirements"].get("job_id") != job["job_id"] or any(loaded["requirements"].get(key) != job.get(key) for key in ("input_identity", "standard_id", "edition", "source_sha256")):
                raise WorkflowError("sampling_identity_mismatch", "Requirements stage belongs to a different job.")
            _note_evidence(data, input_kind=loaded["input_kind"], execution_kind=loaded["execution_kind"],
                           test_only=loaded["test_only"])
            requirement_map = {item["requirement_id"]:item for item in loaded["requirements"]["requirements"]}
            for risk_row in loaded["risk_queue"]["items"]:
                spans = requirement_map.get(risk_row["requirement_id"], {}).get("source_spans", [])
                if not spans or any(span.get("block_id") not in block_map for span in spans):
                    requirement_global = True
                requirements.append({**risk_row, "source_spans":spans})
        semantic_findings: list[dict[str, Any]] = []
        semantic_unresolved: set[str] = set()
        semantic_global = False
        if request.get("semantic_stage_manifest_paths"):
            for path_value in request["semantic_stage_manifest_paths"]:
                loaded = _semantic_stage(path_value, job, request["allow_controlled_test"], quality_purpose)
                _note_evidence(data, input_kind=loaded["input_kind"], execution_kind=loaded["execution_kind"],
                               test_only=loaded["test_only"])
                semantic_findings.extend({"risk_tier":"unknown", "status":"open", "affected_block_ids":[card["block_id"]],
                    "reason":card.get("rationale", "Open semantic review finding."), "card_id":card["card_id"]}
                    for card in loaded.get("cards", []))
                semantic_unresolved.update(loaded.get("unresolved_block_ids", []))
                semantic_global = semantic_global or any(block_id not in block_map for block_id in loaded.get("unresolved_block_ids", []))
                semantic_global = semantic_global or any(card.get("block_id") not in block_map for card in loaded.get("cards", []))
        override_map = _risk_overrides(request, page_map)
        out = []
        current_chapter = "Unclassified"
        for number in range(1, job["physical_pages"] + 1):
            page = page_map[number]
            page_blocks = [block_map[bid] for bid in page["block_ids"]]
            tiers = [data["risk_tiers"].get(block["block_id"], "unknown") for block in page_blocks]
            cards = [*global_cards, *cards_by_item.get(number, [])]
            page_block_ids = {block["block_id"] for block in page_blocks}
            semantic_cards = [card for card in semantic_findings
                              if card.get("status") == "open" and page_block_ids.intersection(card.get("affected_block_ids", []))]
            cards.extend(semantic_cards)
            unresolved = semantic_global or bool(page_block_ids.intersection(semantic_unresolved))
            tier = max(tiers or ["unknown"], key=lambda value: RISK[value])
            if cards:
                tier = max([tier, *(card["risk_tier"] for card in cards)], key=lambda value: RISK[value])
            if requirements:
                page_block_ids = {block["block_id"] for block in page_blocks}
                for req in requirements:
                    if req.get("risk_tier") in RISK and any(span.get("block_id") in page_block_ids for span in req.get("source_spans", [])):
                        tier = max((tier, req["risk_tier"]), key=lambda value: RISK[value])
            if (number in override_map and RISK[override_map[number]] > RISK[tier]
                    and not (tier == "unknown" and override_map[number] == "ordinary")):
                tier = override_map[number]
            heading = None
            for block in page_blocks:
                match = re.search(r"(?m)^\s*(\d+(?:\.\d+)*\s+[^\n]{1,120})", block["original_text"])
                if match:
                    heading = match.group(1).strip()
                    break
            if heading:
                current_chapter = heading
            out.append({"item_id": f"page:{number}", "pdf_page": number,
                        "block_ids": [block["block_id"] for block in page_blocks], "risk_tier": tier,
                        "mandatory": tier != "ordinary" or bool(cards) or unresolved or requirement_global, "chapter": current_chapter,
                        "kind": "page", "locator": f"PDF page {number}",
                        "reason": "Open source or semantic review finding." if cards else ("Unresolved semantic review result." if unresolved else ("Unmapped requirements risk; conservatively mandatory." if requirement_global else ("Risk evidence missing; conservatively mandatory." if tier == "unknown" else f"Source risk: {tier}.")))})
        return out
    if not request.get("articles_stage_manifest_path"):
        raise WorkflowError("translation_stage_required", "Translation sampling requires a committed articles stage.")
    from draft_articles import load_articles_stage
    articles = load_articles_stage(resolve_local_path(request["articles_stage_manifest_path"], require_exists=True),
                                   allow_controlled_test=request["allow_controlled_test"], quality_purpose=quality_purpose)
    if any(articles["report"].get(key) != job.get(key) for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256")):
        raise WorkflowError("sampling_identity_mismatch", "Articles stage belongs to a different job.")
    _note_evidence(data, input_kind=articles["report"]["input_kind"], execution_kind=articles["report"]["execution_kind"],
                   test_only=articles["report"]["test_only"])
    if not articles["report"]["translation_required"]:
        return []
    translation_semantic_findings: list[dict[str, Any]] = []
    translation_semantic_unresolved: set[str] = set()
    translation_semantic_global = False
    if request.get("semantic_stage_manifest_paths"):
        for path_value in request["semantic_stage_manifest_paths"]:
            loaded = _semantic_stage(path_value, job, request["allow_controlled_test"], quality_purpose)
            _note_evidence(data, input_kind=loaded["input_kind"], execution_kind=loaded["execution_kind"],
                           test_only=loaded["test_only"])
            translation_semantic_findings.extend(loaded.get("cards", []))
            translation_semantic_unresolved.update(loaded.get("unresolved_block_ids", []))
            translation_semantic_global = translation_semantic_global or any(
                card.get("block_id") not in data["blocks"] for card in loaded.get("cards", []))
            translation_semantic_global = translation_semantic_global or any(
                block_id not in data["blocks"] for block_id in loaded.get("unresolved_block_ids", []))
    requirement_tiers: dict[str, str] = {}
    requirement_global = False
    for path_value in request.get("requirements_stage_manifest_paths", []):
        from requirements_draft import load_requirements_stage
        loaded = load_requirements_stage(resolve_local_path(path_value, require_exists=True),
                                         allow_controlled_test=request["allow_controlled_test"], quality_purpose=quality_purpose)
        if any(loaded["requirements"].get(key) != job.get(key) for key in ("job_id", "input_identity", "standard_id", "edition", "source_sha256")):
            raise WorkflowError("sampling_identity_mismatch", "Requirements stage belongs to a different job.")
        _note_evidence(data, input_kind=loaded["input_kind"], execution_kind=loaded["execution_kind"],
                       test_only=loaded["test_only"])
        requirement_map = {item["requirement_id"]:item for item in loaded["requirements"]["requirements"]}
        for risk_row in loaded["risk_queue"]["items"]:
            requirement = requirement_map.get(risk_row["requirement_id"], {})
            spans = requirement.get("source_spans", [])
            if not spans or any(span.get("block_id") not in data["blocks"] for span in spans):
                requirement_global = True
            for span in spans:
                block_id = span.get("block_id")
                if block_id:
                    risk = risk_row["risk_tier"] if risk_row["risk_tier"] in RISK else "unknown"
                    requirement_tiers[block_id] = max((requirement_tiers.get(block_id, "ordinary"), risk), key=lambda value:RISK[value])
    review_open_blocks = set()
    review_global = False
    for card in data["review"]["cards"]["cards"]:
        if card["status"] != "open":
            continue
        card_pages = {location.get("pdf_page") for location in card.get("source_locations", [])
                      if isinstance(location.get("pdf_page"), int)}
        if not card_pages and not card.get("affected_block_ids"):
            review_global = True
        review_open_blocks.update(card.get("affected_block_ids", []))
        for location in card.get("source_locations", []):
            page_number = location.get("pdf_page")
            if isinstance(page_number, int):
                review_open_blocks.update(block_id for block_id, block in data["blocks"].items()
                                          if block["source"]["pdf_page"] == page_number)
    page_map = {page["pdf_page"]: page for page in candidate["pages"]}
    overrides = _risk_overrides(request, page_map)
    out = []
    for row in articles["report"]["blocks"]:
        block_id = row["block_id"]
        block = data["blocks"].get(block_id)
        if block is None:
            raise WorkflowError("translation_block_unknown", "Articles include a block absent from the validated candidate.")
        tier = data["risk_tiers"].get(block_id, "unknown")
        if block_id in requirement_tiers:
            tier = max((tier, requirement_tiers[block_id]), key=lambda value:RISK[value])
        article_report = articles["report"]
        related_warnings = [warning for warning in article_report["warnings"] if warning.get("block_id") == block_id]
        related_differences = [difference for difference in article_report["token_differences"] if difference.get("block_id") == block_id]
        missing_translation = block_id in article_report["missing_block_ids"]
        related_cards = [*related_warnings, *related_differences]
        related_semantic = [card for card in translation_semantic_findings if card.get("block_id") == block_id]
        unresolved_semantic = block_id in translation_semantic_unresolved
        review_finding = block_id in review_open_blocks
        override = overrides.get(block["source"]["pdf_page"])
        if override and RISK[override] > RISK[tier] and not (tier == "unknown" and override == "ordinary"):
            tier = override
        out.append({"item_id": f"block:{block_id}", "block_id": block_id,
                    "pdf_page": block["source"]["pdf_page"], "risk_tier": tier,
                    "mandatory": tier != "ordinary" or bool(related_cards) or missing_translation or bool(related_semantic) or unresolved_semantic or review_finding or requirement_global or review_global or translation_semantic_global,
                    "chapter": block.get("section", "Unclassified"),
                    "kind": block["kind"], "locator": block["source"]["locator"],
                    "reason": "Translation/source quality finding." if related_cards or missing_translation else ("Source review finding." if review_finding else ("Semantic review finding." if related_semantic else ("Unresolved semantic review result." if unresolved_semantic else ("Unmapped semantic result; conservatively mandatory." if translation_semantic_global else ("Unmapped upstream review risk; conservatively mandatory." if requirement_global or review_global else f"Source risk: {tier}.")))))})
    return out


def _rank(identity: str, stage_kind: str, seed: str, item_id: str) -> str:
    return hashlib.sha256(canonical_json([identity, stage_kind, seed, item_id])).hexdigest()


def _make_plan(request: dict[str, Any], data: dict[str, Any], population: list[dict[str, Any]]) -> dict[str, Any]:
    ids = [row["item_id"] for row in population]
    if len(ids) != len(set(ids)):
        raise WorkflowError("population_duplicate_id", "Validated sampling population contains duplicate item IDs.")
    # A caller-provided override can add obligations but must never erase a validated upstream requirement.
    mandatory = [row for row in population if row["mandatory"]]
    ordinary = [row for row in population if not row["mandatory"] and row["risk_tier"] == "ordinary"]
    if len(ordinary) + len(mandatory) != len(population):
        raise WorkflowError("risk_evidence_incomplete", "Every sampling unit must have validated ordinary or mandatory risk evidence.")
    n = len(population)
    base_n = 0 if n == 0 else min(n, max(10, math.ceil(0.05 * n)))
    target = min(base_n, len(ordinary))
    ranked = sorted(ordinary, key=lambda row: (_rank(data["job"]["manifest"]["input_identity"], request["stage_kind"], request["seed"], row["item_id"]), row["item_id"]))
    strata: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in ranked:
        strata.setdefault((row["chapter"], row["kind"]), []).append(row)
    representatives = [values[0] for _, values in sorted(strata.items())]
    selected = list(representatives)
    for row in ranked:
        if len(selected) >= max(target, len(representatives)):
            break
        if row not in selected:
            selected.append(row)
    sample_ids = [row["item_id"] for row in selected]
    mandatory_ids = [row["item_id"] for row in mandatory]
    population_hash = hashlib.sha256(canonical_json(population)).hexdigest()
    return {"schema_version":"1.0", "rule_version":"sampling-1", "stage_kind":request["stage_kind"],
        "job_id":data["job"]["manifest"]["job_id"], "input_identity":data["job"]["manifest"]["input_identity"],
        "standard_id":data["job"]["manifest"]["standard_id"], "edition":data["job"]["manifest"]["edition"],
        "source_sha256":data["job"]["manifest"]["source_sha256"], "seed":request["seed"],
        "input_kind":data["evidence"]["input_kind"], "execution_kind":data["evidence"]["execution_kind"],
        "evidence_kind":"test_only" if data["evidence"]["test_only"] else "actual",
        "test_only":data["evidence"]["test_only"],
        "seed_sha256":hashlib.sha256(canonical_json([data["job"]["manifest"]["input_identity"], request["stage_kind"], request["seed"]])).hexdigest(),
        "N":n, "base_n":base_n, "ordinary_population_count":len(ordinary), "ordinary_target":target,
        "ordinary_sample_ids":sample_ids, "mandatory_review_ids":mandatory_ids,
        "union_ids":list(dict.fromkeys([*sample_ids, *mandatory_ids])),
        "stratification_additions":max(0, len(representatives)-target),
        "stratification_note":"Each non-empty chapter × type stratum is represented first; all representatives are retained even when they exceed the ordinary target.",
        "ordinary_shortfall":max(0, base_n-len(ordinary)), "population_sha256":population_hash,
        "rank_algorithm":"SHA256(canonical_json([source_identity, stage_kind, seed, item_id])) ascending; item_id breaks ties.",
        "population":population, "request":request}


def _input_paths(request: dict[str, Any], data: dict[str, Any], manifest_path: Path) -> dict[str, Path]:
    paths = {"job_manifest":manifest_path, "candidate_stage_manifest":data["candidate_path"],
             "source_review_stage_manifest":data["review_path"]}
    review_roles = {item["role"]:item["path"] for item in data["review"]["manifest"]["inputs"]}
    if review_roles.get("risk_map"):
        paths["source_risk_map"] = resolve_local_path(review_roles["risk_map"], require_exists=True)
    for index, value in enumerate(request.get("requirements_stage_manifest_paths", [])):
        paths[f"requirements_stage_manifest_{index:04d}"] = resolve_local_path(value, require_exists=True)
    if request.get("articles_stage_manifest_path"):
        paths["articles_stage_manifest"] = resolve_local_path(request["articles_stage_manifest_path"], require_exists=True)
    for index, value in enumerate(request.get("semantic_stage_manifest_paths", [])):
        paths[f"semantic_stage_manifest_{index:04d}"] = resolve_local_path(value, require_exists=True)
    return paths


def _input_records(request: dict[str, Any], data: dict[str, Any], manifest_path: Path) -> list[dict[str, str]]:
    return [{"role":role, "path":str(path), "sha256":hash_file(path)}
            for role, path in sorted(_input_paths(request, data, manifest_path).items())]


def _render_review_material(plan: dict[str, Any]) -> bytes:
    lines = ["# Sampling review material", "", "> Sampling plan only; this file does not record that a person reviewed the items.", "",
        f"- Stage: {plan['stage_kind']}", f"- Population: {plan['N']}", f"- Ordinary target: {plan['ordinary_target']}",
        f"- Mandatory review: {len(plan['mandatory_review_ids'])}", "", "## Items", ""]
    selected = set(plan["union_ids"])
    for row in plan["population"]:
        if row["item_id"] in selected:
            lines.append(f"- **{row['item_id']}** — {row['locator']}; {row['chapter']}; {row['risk_tier']}; {row['reason']}")
    if not selected:
        lines.append("No population items.")
    return ("\n".join(lines)+"\n").encode("utf-8")


def plan(request_path: Path) -> int:
    request = _request(request_path)
    manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
    request = {**request, "manifest_path":str(manifest_path)}
    for name in ("candidate_stage_manifest_path", "source_review_stage_manifest_path", "articles_stage_manifest_path"):
        if request.get(name):
            request[name] = str(resolve_local_path(request[name], require_exists=True))
    request["requirements_stage_manifest_paths"] = [str(resolve_local_path(value, require_exists=True))
        for value in request.get("requirements_stage_manifest_paths", [])]
    request["semantic_stage_manifest_paths"] = [str(resolve_local_path(value, require_exists=True))
        for value in request.get("semantic_stage_manifest_paths", [])]
    data = _source_inputs(request)
    if ((data["candidate"].get("input_kind") == "synthetic" or
         data["candidate"].get("producer", {}).get("execution_kind") == "controlled_test")
            and not request["allow_controlled_test"]):
        raise WorkflowError("controlled_test_forbidden", "Synthetic or controlled source evidence requires allow_controlled_test=true.")
    from quality_control import assert_quality_consumable
    quality_epoch = assert_quality_consumable(manifest_path, stage_kind="source_sampling" if request["stage_kind"]=="source" else "translation_sampling")
    population = _build_population(request, data)
    result = _make_plan(request, data, population)
    result["quality_epoch"] = quality_epoch
    validate_workflow_document(result, "sampling_plan")
    output_bytes = {"sampling-plan.json":canonical_json(result), "review-material.md":_render_review_material(result)}
    inputs = _input_records(request, data, manifest_path)
    stage_dir = resolve_workflow_stage_directory(data["job"], request["stage_id"])
    record = build_workflow_stage_record(job=data["job"], stage_id=request["stage_id"], stage_type="sampling",
        request=request, inputs=inputs, outputs=[{"path":name,"sha256":hashlib.sha256(contents).hexdigest()} for name,contents in sorted(output_bytes.items())])
    created = commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=output_bytes)
    return _response("complete", "planned" if created else "idempotent", [*OUTPUTS,"stage-manifest.json"])


def load_sampling_stage(stage_manifest_path: Path, *, allow_controlled_test: bool = False) -> dict[str, Any]:
    """Authorize and validate a committed sampling stage for ordinary use."""
    return _load_sampling_stage(stage_manifest_path, allow_controlled_test=allow_controlled_test, control_record=False)


def validate_sampling_stage_for_control(stage_manifest_path: Path) -> dict[str, Any]:
    """Integrity-only validation used to bind a new control event to its historical sample."""
    return _load_sampling_stage(stage_manifest_path, allow_controlled_test=True, control_record=True)


def _load_sampling_stage(stage_manifest_path: Path, *, allow_controlled_test: bool, control_record: bool) -> dict[str, Any]:
    """Validate a committed sampling stage and recompute its bound sampling plan."""
    stage = validate_workflow_stage(stage_manifest_path, expected_stage_type="sampling", allow_controlled_test=allow_controlled_test)
    record = stage["manifest"]
    committed_plan = load_workflow_request(stage["output_paths"]["sampling-plan.json"], "sampling_plan")
    roles = {item["role"]: item["path"] for item in record["inputs"]}
    candidate_path, review_path, manifest_path = (roles.get(name) for name in ("candidate_stage_manifest", "source_review_stage_manifest", "job_manifest"))
    if not candidate_path or not review_path or not manifest_path:
        raise WorkflowError("sampling_inputs_missing", "Sampling stage does not bind its required upstream stages.")
    payload = committed_plan["request"]
    if control_record:
        current_epoch = committed_plan.get("quality_epoch")
    else:
        from quality_control import assert_quality_consumable, resolve_quality_control
        consumer_stage = "source_sampling" if payload["stage_kind"]=="source" else "translation_sampling"
        control_state = resolve_quality_control(Path(manifest_path), stage_kind=consumer_stage)
        current_epoch = assert_quality_consumable(Path(manifest_path), stage_kind=consumer_stage)
        if "quality_epoch" not in committed_plan and control_state["events"]:
            raise WorkflowError("stale_sampling_plan", "A sampling plan without a quality epoch cannot be consumed after control events exist.")
        if committed_plan.get("quality_epoch") != current_epoch:
            raise WorkflowError("stale_sampling_plan", "Sampling plan quality epoch changed; create a new plan.")
    if payload.get("stage_id") != record["stage_id"] or payload.get("manifest_path") != manifest_path:
        raise WorkflowError("sampling_request_mismatch", "Committed sampling request differs from its bound stage inputs.")
    if hashlib.sha256(canonical_json(payload)).hexdigest() != record["request_sha256"]:
        raise WorkflowError("sampling_request_mismatch", "Committed sampling request hash differs from its stage manifest.")
    if committed_plan.get("job_id") != record["job_id"]:
        raise WorkflowError("sampling_identity_mismatch", "Sampling plan identity differs from its committed stage.")
    quality_purpose = "diagnostic_recheck" if control_record else "ordinary_consume"
    data = _source_inputs(payload)
    expected_inputs = _input_paths(payload, data, Path(manifest_path))
    if set(roles) != set(expected_inputs) or any(Path(roles[role]) != expected_inputs[role] for role in expected_inputs):
        raise WorkflowError("sampling_input_set_mismatch", "Sampling stage input roles differ from its source-bound request.")
    population = _build_population(payload, data, quality_purpose)
    if not allow_controlled_test and (
            data["evidence"]["input_kind"] == "synthetic"
            or data["evidence"]["execution_kind"] == "controlled_test"
            or data["evidence"]["test_only"]):
        raise WorkflowError("controlled_test_forbidden", "This consumer has not authorized synthetic or controlled-test sampling evidence.")
    computed = _make_plan(payload, data, population)
    if "quality_epoch" in committed_plan:
        computed["quality_epoch"] = current_epoch
    if canonical_json(computed) != canonical_json(committed_plan):
        raise WorkflowError("sampling_recomputation_mismatch", "Committed sampling plan differs from current bound source stages.")
    if stage["output_paths"]["review-material.md"].read_bytes() != _render_review_material(computed):
        raise WorkflowError("sampling_material_recomputation_mismatch", "Committed review material differs from the recomputed selection.")
    return {"stage":stage, "plan":computed, "output_paths":stage["output_paths"], "quality_purpose":quality_purpose,
            "input_kind":computed["input_kind"], "execution_kind":computed["execution_kind"],
            "evidence_kind":computed["evidence_kind"],
            "source_identity":{"job_id":data["job"]["manifest"]["job_id"],
                "input_identity":data["job"]["manifest"]["input_identity"],
                "standard_id":data["job"]["manifest"]["standard_id"],
                "edition":data["job"]["manifest"]["edition"],
                "source_sha256":data["job"]["manifest"]["source_sha256"]},
            "test_only":data["evidence"]["test_only"]}


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    command = sub.add_parser("plan")
    command.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        request_path = resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd()/args.request), require_exists=True)
        return plan(request_path)
    except (WorkflowError, ContractError) as error:
        status = "conflict" if error.code in {"stage_conflict", "stage_input_changed", "stage_registration_mismatch", "sampling_recomputation_mismatch", "sampling_material_recomputation_mismatch", "stage_commit_failed"} else "blocked" if error.code in {"controlled_test_forbidden", "candidate_pages_incomplete", "risk_evidence_incomplete", "translation_stage_required", "control_chain_invalid", "control_chain_unsupported", "quality_paused", "control_lock_held", "semantic_stage_loader_unavailable"} else "rejected"
        return _response(status, error.code, message=str(error))
    except (OSError, ValueError, KeyError, TypeError):
        return _response("rejected", "filesystem_or_manifest_error")


if __name__ == "__main__":
    raise SystemExit(main())
