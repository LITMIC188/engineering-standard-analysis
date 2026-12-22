"""Build source-bound Chinese and bilingual draft articles from #7 translations."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from job_contract import ContractError, canonical_json, hash_file, load_json, resolve_local_path
from json_io import configure_utf8_output
from source_contract import validate_stage
from validate_translation import COMPARE_RE, EQUATION_RE, FORMULA_RE, digits, unit_tokens
from workflow_contract import (
    WorkflowError,
    build_workflow_stage_record,
    commit_workflow_stage,
    load_workflow_request,
    resolve_workflow_stage_directory,
    validate_current_quality_chain,
    validate_pending_review_scope,
    validate_workflow_document,
    validate_workflow_job,
    validate_workflow_stage,
)
from workflow_task import load_translation_stage, validate_evaluation_requirements_scope


EXIT_CODES = {"complete": 0, "blocked": 2, "rejected": 3, "conflict": 4}
ZH_LANGS = ("zh", "zh-cn", "zh-hans", "zh-hant", "中文", "chinese")


def _response(status: str, code: str, *, output_files: list[str] | None = None,
              message: str | None = None, counts: dict[str, int] | None = None) -> int:
    payload: dict[str, Any] = {"status": status, "code": code, "output_files": output_files or [],
                               "next_steps": [] if status == "complete" else [message or "Inspect source and translation evidence; retry with a new stage_id."]}
    if counts is not None:
        payload["counts"] = counts
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return EXIT_CODES[status]


def _ordered_blocks(candidate: dict[str, Any], expected_ids: list[str]) -> list[dict[str, Any]]:
    by_id = {block.get("block_id"): block for block in candidate.get("blocks", []) if isinstance(block, dict)}
    if len(by_id) != len(candidate.get("blocks", [])) or not set(expected_ids) <= set(by_id):
        raise WorkflowError("source_scope_mismatch", "The current #6 ready scope must name unique blocks present in its candidate stage.")
    page_warnings = {page.get("pdf_page"): page.get("warnings", []) for page in candidate.get("pages", [])
                     if isinstance(page, dict)}
    ordered = sorted((by_id[block_id] for block_id in expected_ids),
                     key=lambda block: (block["source"]["pdf_page"], block.get("read_order", 0), block["block_id"]))
    return [{**block, "page_warnings": page_warnings.get(block["source"]["pdf_page"], [])} for block in ordered]


def _token_check(block: dict[str, Any], translation: str) -> list[dict[str, Any]]:
    source = block["original_text"]
    checks: list[tuple[str, Any, Any]] = [
        ("numbers", digits(source), digits(translation)),
        ("units", unit_tokens(source), unit_tokens(translation)),
        ("comparisons", re.findall(COMPARE_RE, source), re.findall(COMPARE_RE, translation)),
        ("formulas", FORMULA_RE.findall(source), FORMULA_RE.findall(translation)),
        ("equations", [re.sub(r"\s+", "", m.group(0)) for m in EQUATION_RE.finditer(source)],
         [re.sub(r"\s+", "", m.group(0)) for m in EQUATION_RE.finditer(translation)]),
    ]
    found = [{"block_id": block["block_id"], "kind": name, "source_tokens": list(left.elements()) if hasattr(left, "elements") else left,
              "translation_tokens": list(right.elements()) if hasattr(right, "elements") else right}
             for name, left, right in checks if left != right]
    for protected in block.get("protected_tokens", []):
        if isinstance(protected, str) and (protected not in source or protected not in translation):
            found.append({"block_id": block["block_id"], "kind": "protected_token", "token": protected,
                          "source_tokens": [protected] if protected in source else [],
                          "translation_tokens": [protected] if protected in translation else []})
    return found


def _current_scope(manifest_path: Path, candidate_path: Path, advance_path: Path,
                   allow_controlled_test: bool, quality_purpose: str = "ordinary_consume",
                   evaluation_only: bool = False, block_ids: list[str] | None = None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    job = validate_workflow_job(manifest_path)
    advance = validate_stage(advance_path, expected_stage_type="source_advance")
    from source_review import _validate_candidate
    candidate, candidate_outputs, candidate_record = _validate_candidate(candidate_path, job["manifest"])
    candidate_stage = {"manifest": candidate_record, "output_paths": candidate_outputs}
    draft = load_json(advance["output_paths"]["draft-input.json"])
    current_ids = block_ids if evaluation_only else draft.get("ready_for_draft")
    if not isinstance(current_ids, list) or not current_ids:
        raise WorkflowError("block_not_ready", "The current #6 scope has no ready blocks.")
    if evaluation_only:
        quality = validate_pending_review_scope(manifest_path, advance_path, candidate_path, current_ids,
            allow_controlled_test=allow_controlled_test, quality_purpose=quality_purpose, consumer_stage="translation")
    else:
        quality = validate_current_quality_chain(manifest_path, advance_path, candidate_path, current_ids,
            allow_controlled_test=allow_controlled_test, consumer_stage="translation", quality_purpose=quality_purpose)
    if not evaluation_only and quality["draft"].get("ready_for_draft") != current_ids:
        raise WorkflowError("source_scope_mismatch", "The saved #6 scope differs from its live recomputation.")
    blocks = _ordered_blocks(candidate, current_ids)
    if quality["blocks"] != blocks:
        # #7 returns the requested blocks in request order; source ordering is established here.
        if {item["block_id"] for item in quality["blocks"]} != set(current_ids):
            raise WorkflowError("source_scope_mismatch", "The current #7 source scope differs from #6 ready blocks.")
    return job, candidate_stage, advance, blocks


def _render(blocks: list[dict[str, Any]], translations: dict[str, dict[str, Any]],
            *, identity: dict[str, Any], input_kind: str, execution_kind: str,
            test_only: bool, evaluation_only: bool = False,
            requirements_stage_manifest_path: str | None = None) -> tuple[dict[str, bytes], dict[str, Any]]:
    lang = str(blocks[0].get("source_lang", "und")).lower() if blocks else "und"
    translation_required = not (lang in ZH_LANGS or lang.startswith("zh-"))
    source_parts: list[str] = ["# Source draft", "", "> DRAFT — source remains unreviewed", ""]
    zh_parts: list[str] = ["# 中文稿", "", "> DRAFT — source and translation remain unreviewed", ""]
    bi_parts: list[str] = ["# 中英双语稿", "", "> DRAFT — source and translation remain unreviewed", ""]
    warnings: list[dict[str, Any]] = []
    differences: list[dict[str, Any]] = []
    missing: list[str] = []
    rows: list[dict[str, Any]] = []
    for block in blocks:
        block_id = block["block_id"]
        original = block["original_text"]
        source = block.get("source", {})
        marker = f"<!-- block_id:{block_id} page:{source.get('pdf_page')} -->"
        source_parts.extend([marker, original, ""])
        for warning in [*block.get("warnings", []), *block.get("page_warnings", [])]:
            warnings.append({"block_id": block_id, "source": source, "warning": warning})
        if not translation_required:
            zh_text = original
            bi_text = original
            translation_state = "not_required"
        elif block_id not in translations:
            missing.append(block_id)
            zh_text = f"> INCOMPLETE — translation missing for {block_id}\n\n[TRANSLATION MISSING: {block_id}]"
            bi_text = f"{original}\n\n> INCOMPLETE — translation missing for {block_id}\n\n[TRANSLATION MISSING: {block_id}]"
            translation_state = "missing"
        else:
            translation = translations[block_id]
            zh_text = translation["translation"]
            bi_text = f"{original}\n\n{zh_text}"
            translation_state = "available_unreviewed"
            differences.extend(_token_check(block, zh_text))
        zh_parts.extend([marker, zh_text, ""])
        bi_parts.extend([marker, bi_text, ""])
        translation_lineage = translations.get(block_id)
        lineage = None if translation_lineage is None else {
            "task_id": translation_lineage["task_id"], "attempt_id": translation_lineage["attempt_id"],
            "task_ref": translation_lineage["task_ref"], "producer": translation_lineage["producer"],
            "execution_kind": translation_lineage["execution_kind"],
            "evidence_kind": translation_lineage["evidence_kind"], "test_only": translation_lineage["test_only"]}
        rows.append({"block_id": block_id, "source": source, "translation_status": translation_state,
                     "human_reviewed": False, "translation_lineage": lineage})
    status = "incomplete" if missing else "complete"
    report = {"schema_version": "1.0", **{key: identity[key] for key in
              ("job_id", "input_identity", "standard_id", "edition", "source_sha256")},
              "status": status, "translation_required": translation_required,
              "human_review_status": "unreviewed", "review_status": "draft", "input_kind": input_kind,
              "execution_kind": execution_kind, "test_only": test_only, "blocks": rows,
              "missing_block_ids": missing, "token_differences": differences, "warnings": warnings}
    if evaluation_only:
        report.update({"evaluation_only": True, "source_status": "source_pending_review", "pass_eligible": False,
            "human_reviewed": False, "requirements_stage_manifest_path": requirements_stage_manifest_path})
    validate_workflow_document(report, "draft_articles_report")
    return {"source.md": ("\n".join(source_parts).rstrip() + "\n").encode("utf-8"),
            "zh.md": ("\n".join(zh_parts).rstrip() + "\n").encode("utf-8"),
            "bilingual.md": ("\n".join(bi_parts).rstrip() + "\n").encode("utf-8"),
            "translation-report.json": canonical_json(report)}, report


def build(request_path: Path) -> int:
    request = load_workflow_request(request_path, "draft_articles_request")
    evaluation_only = request.get("evaluation_only", False)
    manifest_path = resolve_local_path(request["manifest_path"], require_exists=True)
    candidate_path = resolve_local_path(request["candidate_stage_manifest_path"], require_exists=True)
    advance_path = resolve_local_path(request["source_advance_manifest_path"], require_exists=True)
    job, candidate_stage, advance, blocks = _current_scope(manifest_path, candidate_path, advance_path,
        request["allow_controlled_test"], evaluation_only=evaluation_only, block_ids=request["expected_block_ids"] if evaluation_only else None)
    ordered_ids = [block["block_id"] for block in blocks]
    if len(request["expected_block_ids"]) != len(ordered_ids) or set(request["expected_block_ids"]) != set(ordered_ids):
        raise WorkflowError("source_scope_mismatch", "expected_block_ids must exactly equal the ordered current #6 ready scope.")
    lang = str(blocks[0].get("source_lang", "und")).lower() if blocks else "und"
    translations: dict[str, dict[str, Any]] = {}
    translation_stages: list[tuple[Path, dict[str, Any]]] = []
    if lang not in ZH_LANGS and not lang.startswith("zh-"):
        for path_value in request["translation_stage_manifest_paths"]:
            path = resolve_local_path(path_value, require_exists=True)
            loaded = load_translation_stage(path, allow_controlled_test=request["allow_controlled_test"],
                                            allow_evaluation_only=evaluation_only)
            translation = loaded["translation"]
            if evaluation_only and (not translation.get("evaluation_only") or
                    resolve_local_path(translation.get("requirements_stage_manifest_path", ""), require_exists=True) !=
                    resolve_local_path(request["requirements_stage_manifest_path"], require_exists=True)):
                raise WorkflowError("evaluation_lineage_mismatch", "Evaluation articles require translations bound to the same pending requirements stage.")
            if not evaluation_only and translation.get("evaluation_only"):
                raise WorkflowError("evaluation_only_rejected", "Evaluation-only translations cannot enter ordinary article output.")
            if (translation["job_id"] != job["manifest"]["job_id"] or
                    translation["input_identity"] != job["manifest"]["input_identity"] or
                    translation["source_sha256"] != job["manifest"]["source_sha256"]):
                raise WorkflowError("translation_identity_mismatch", "Translation identity differs from the current source job.")
            block_id = translation["block_id"]
            if block_id not in {block["block_id"] for block in blocks}:
                raise WorkflowError("translation_out_of_scope", "A translation stage contains a block outside the current #6 ready scope.")
            if block_id in translations:
                raise WorkflowError("duplicate_translation", "More than one validated translation was supplied for a source block.")
            block = next(block for block in blocks if block["block_id"] == block_id)
            if translation["original_text"] != block["original_text"] or translation["source"] != block["source"]:
                raise WorkflowError("translation_source_mismatch", "Translation original text or source locator differs from the current candidate block.")
            translations[block_id] = translation
            translation_stages.append((path, loaded))
    if evaluation_only:
        quality = validate_pending_review_scope(manifest_path, advance_path, candidate_path,
            [block["block_id"] for block in blocks], allow_controlled_test=request["allow_controlled_test"], consumer_stage="translation")
        evaluation_requirements = validate_evaluation_requirements_scope(
            request["requirements_stage_manifest_path"], job, quality, [block["block_id"] for block in blocks],
            allow_controlled_test=request["allow_controlled_test"])
    else:
        quality = validate_current_quality_chain(manifest_path, advance_path, candidate_path,
            [block["block_id"] for block in blocks], allow_controlled_test=request["allow_controlled_test"], consumer_stage="translation")
    output_bytes, report = _render(blocks, translations, identity=job["manifest"], input_kind=quality["input_kind"],
        execution_kind=quality["execution_kind"], test_only=quality["test_only"] or any(stage["test_only"] for _, stage in translation_stages),
        evaluation_only=evaluation_only, requirements_stage_manifest_path=request.get("requirements_stage_manifest_path"))
    stage_dir = resolve_workflow_stage_directory(job, request["stage_id"])
    input_records = [
        {"role": "candidate_stage_manifest", "path": str(candidate_path), "sha256": hash_file(candidate_path)},
        {"role": "source_advance_manifest", "path": str(advance_path), "sha256": hash_file(advance_path)},
    ]
    if evaluation_only:
        requirements_path = resolve_local_path(request["requirements_stage_manifest_path"], require_exists=True)
        input_records.append({"role": "evaluation_requirements_stage_manifest", "path": str(requirements_path),
                              "sha256": hash_file(requirements_path)})
        for name, artifact_path in sorted(evaluation_requirements["output_paths"].items()):
            input_records.append({"role": f"evaluation_requirements_output_{name.replace('.', '_')}",
                                  "path": str(artifact_path), "sha256": hash_file(artifact_path)})
    for index, (path, _) in enumerate(translation_stages):
        input_records.append({"role": f"translation_stage_manifest_{index:04d}", "path": str(path), "sha256": hash_file(path)})
    for role, value in (("candidate_output", candidate_stage["output_paths"]["candidates.json"]),
                        ("source_advance_output", advance["output_paths"]["draft-input.json"])):
        input_records.append({"role": role, "path": str(value), "sha256": hash_file(value)})
    for index, (path, _) in enumerate(translation_stages):
        validation = validate_workflow_stage(path, expected_stage_type="task_import",
                                             allow_controlled_test=request["allow_controlled_test"])
        for name, artifact_path in sorted(validation["output_paths"].items()):
            input_records.append({"role": f"translation_{index:04d}_{name.replace('.', '_')}",
                                  "path": str(artifact_path), "sha256": hash_file(artifact_path)})
    outputs = [{"path": name, "sha256": hashlib.sha256(contents).hexdigest()} for name, contents in sorted(output_bytes.items())]
    record = build_workflow_stage_record(job=job, stage_id=request["stage_id"], stage_type="draft_articles",
                                         request=request, inputs=input_records, outputs=outputs)
    created = commit_workflow_stage(stage_dir=stage_dir, record=record, output_bytes=output_bytes)
    return _response("complete", "built" if created else "idempotent", output_files=[*output_bytes, "stage-manifest.json"],
                     counts={"blocks": len(blocks), "missing_translations": len(report["missing_block_ids"]),
                             "token_differences": len(report["token_differences"])})


def load_articles_stage(stage_manifest_path: Path, *, allow_controlled_test: bool = False,
                        quality_purpose: str = "ordinary_consume", allow_evaluation_only: bool = False) -> dict[str, Any]:
    """Revalidate source and #7 translation inputs, then recompute—not trust—the report."""
    if load_json(stage_manifest_path).get("stage_type") == "evaluation_units":
        from evaluation_units import load_evaluation_units_stage

        return load_evaluation_units_stage(stage_manifest_path, allow_controlled_test=allow_controlled_test,
            allow_evaluation_only=allow_evaluation_only, quality_purpose=quality_purpose)
    stage = validate_workflow_stage(stage_manifest_path, expected_stage_type="draft_articles",
                                    allow_controlled_test=allow_controlled_test)
    saved_report = load_workflow_request(stage["output_paths"]["translation-report.json"], "draft_articles_report")
    evaluation_only = saved_report.get("evaluation_only", False)
    if evaluation_only and not allow_evaluation_only:
        raise WorkflowError("evaluation_only_rejected", "Evaluation-only articles are available only to evaluation consumers.")
    roles = {item["role"]: Path(item["path"]) for item in stage["manifest"]["inputs"]}
    candidate_path = roles["candidate_stage_manifest"]
    advance_path = roles["source_advance_manifest"]
    manifest_path = stage["job"]["manifest_path"]
    job, candidate_stage, advance, blocks = _current_scope(manifest_path, candidate_path, advance_path,
        allow_controlled_test, quality_purpose, evaluation_only,
        [block["block_id"] for block in saved_report.get("blocks", [])] if evaluation_only else None)
    translations: dict[str, dict[str, Any]] = {}
    test_only = False
    for role in sorted(role for role in roles if role.startswith("translation_stage_manifest_")):
        loaded = load_translation_stage(roles[role], allow_controlled_test=allow_controlled_test,
                                        quality_purpose=quality_purpose, allow_evaluation_only=evaluation_only)
        translation = loaded["translation"]
        if evaluation_only:
            translation_requirements = translation.get("requirements_stage_manifest_path")
            report_requirements = saved_report.get("requirements_stage_manifest_path")
            if (not translation.get("evaluation_only") or not isinstance(translation_requirements, str)
                    or not isinstance(report_requirements, str)
                    or resolve_local_path(translation_requirements, require_exists=True)
                    != resolve_local_path(report_requirements, require_exists=True)):
                raise WorkflowError("evaluation_lineage_mismatch", "Saved evaluation articles contain translations from another requirements stage.")
        if not evaluation_only and translation.get("evaluation_only"):
            raise WorkflowError("evaluation_only_rejected", "Evaluation-only translations cannot enter ordinary articles.")
        if translation["block_id"] in translations or translation["block_id"] not in {b["block_id"] for b in blocks}:
            raise WorkflowError("translation_scope_mismatch", "Saved translation stage set contains duplicate or out-of-scope blocks.")
        block = next(b for b in blocks if b["block_id"] == translation["block_id"])
        if translation["original_text"] != block["original_text"] or translation["source"] != block["source"]:
            raise WorkflowError("translation_source_mismatch", "A saved translation no longer matches its current source block.")
        translations[translation["block_id"]] = translation
        test_only = test_only or loaded["test_only"]
    if evaluation_only:
        quality = validate_pending_review_scope(manifest_path, advance_path, candidate_path,
            [block["block_id"] for block in blocks], allow_controlled_test=allow_controlled_test,
            quality_purpose=quality_purpose, consumer_stage="translation")
        report_requirements_path = saved_report.get("requirements_stage_manifest_path")
        recorded_requirements_path = roles.get("evaluation_requirements_stage_manifest")
        if (not isinstance(report_requirements_path, str) or recorded_requirements_path is None
                or resolve_local_path(report_requirements_path, require_exists=True)
                != resolve_local_path(str(recorded_requirements_path), require_exists=True)):
            raise WorkflowError("evaluation_lineage_mismatch", "Evaluation article manifest does not bind the requirements stage named in its report.")
        evaluation_requirements = validate_evaluation_requirements_scope(report_requirements_path, job, quality,
            [block["block_id"] for block in blocks], allow_controlled_test=allow_controlled_test)
        recorded_output_roles = {role for role in roles if role.startswith("evaluation_requirements_output_")}
        expected_output_roles = {f"evaluation_requirements_output_{name.replace('.', '_')}"
                                 for name in evaluation_requirements["output_paths"]}
        if recorded_output_roles != expected_output_roles:
            raise WorkflowError("evaluation_lineage_mismatch", "Evaluation article stage does not bind every requirements output.")
    else:
        quality = validate_current_quality_chain(manifest_path, advance_path, candidate_path,
            [block["block_id"] for block in blocks], allow_controlled_test=allow_controlled_test,
            consumer_stage="translation", quality_purpose=quality_purpose)
    outputs, report = _render(blocks, translations, identity=job["manifest"], input_kind=quality["input_kind"],
        execution_kind=quality["execution_kind"], test_only=quality["test_only"] or test_only,
        evaluation_only=evaluation_only, requirements_stage_manifest_path=saved_report.get("requirements_stage_manifest_path"))
    for filename, contents in outputs.items():
        if stage["output_paths"][filename].read_bytes() != contents:
            raise WorkflowError("articles_recomputation_mismatch", "Saved articles differ from current source and validated translations.")
    return {"report": report, "blocks": blocks, "translations": translations,
            "output_paths": stage["output_paths"], "test_only": report["test_only"],
            "input_kind": report["input_kind"], "execution_kind": report["execution_kind"],
            "evaluation_only": report.get("evaluation_only", False), "source_status": report.get("source_status"),
            "pass_eligible": report.get("pass_eligible", False), "human_reviewed": report.get("human_reviewed", False),
            "requirements_stage_manifest_path": report.get("requirements_stage_manifest_path")}


def main(argv: list[str] | None = None) -> int:
    configure_utf8_output()
    parser = argparse.ArgumentParser(description="Build source-bound Chinese and bilingual article drafts.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    command = subparsers.add_parser("build")
    command.add_argument("--request", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        request_path = resolve_local_path(str(args.request if args.request.is_absolute() else Path.cwd() / args.request), require_exists=True)
        return build(request_path)
    except WorkflowError as error:
        if error.code in {"stage_conflict", "stage_input_changed", "source_hash_mismatch", "policy_hash_mismatch", "snapshot_recomputation_mismatch", "stage_registration_mismatch", "input_changed", "stale_task", "articles_recomputation_mismatch"}:
            return _response("conflict", error.code, message=str(error))
        if error.code in {"block_not_ready", "controlled_test_forbidden", "control_chain_invalid", "control_chain_unsupported", "quality_paused", "control_lock_held", "source_evidence_unknown"}:
            return _response("blocked", error.code, message=str(error))
        return _response("rejected", error.code, message=str(error))
    except ContractError as error:
        if error.code in {"stage_conflict", "stage_input_changed", "source_hash_mismatch", "policy_hash_mismatch", "snapshot_recomputation_mismatch", "stage_registration_mismatch", "input_changed"}:
            return _response("conflict", error.code, message=str(error))
        if error.code in {"controlled_test_forbidden", "source_changed", "candidate_page_missing", "machine_validation_blocked"}:
            return _response("blocked", error.code, message=str(error))
        return _response("rejected", error.code, message=str(error))
    except (OSError, ValueError, KeyError, TypeError):
        return _response("rejected", "filesystem_or_manifest_error")


if __name__ == "__main__":
    raise SystemExit(main())
